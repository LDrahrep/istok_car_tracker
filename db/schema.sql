-- Этап 1 миграции: сырой захват посуточных снапшотов карпулов.
--
-- Почему «сырой», а не финальная модель: задача первого этапа — перестать
-- терять данные, а не спроектировать всё сразу. Нормализация (person / sites /
-- presence) приедет следующим этапом и будет строиться ИЗ этой таблицы.
--
-- Что эта таблица чинит прямо сейчас:
--   1. Ротация week1..week4 даёт глубину ровно 28 дней, дальше week4
--      затирается безвозвратно. Здесь история живёт вечно.
--   2. В week2 намерено 366 дублей из 854 пар (водитель, дата): GAS-функция
--      hasSnapshotKey_ написана ровно для защиты от этого, но нигде не
--      вызывается. Первичный ключ делает дубль физически невозможным.
--   3. Пассажиры лежали в четырёх колонках Passenger1..4 — лимит был
--      артефактом листа. Здесь это массив с явным CHECK.

CREATE TABLE IF NOT EXISTS carpool_snapshot (
    snapshot_date date        NOT NULL,
    telegram_id   bigint      NOT NULL,
    driver_name   text        NOT NULL,
    phone         text        NOT NULL DEFAULT '',
    shift_raw     text        NOT NULL DEFAULT '',
    site_raw      text        NOT NULL DEFAULT '',
    passengers    text[]      NOT NULL DEFAULT '{}',

    -- Откуда строка: 'live' (ежедневный прогон) или 'backfill:week2' и т.п.
    source        text        NOT NULL,
    captured_at   timestamptz NOT NULL DEFAULT now(),
    -- Сколько раз эту пару (водитель, дата) записывали. >1 означает повторный
    -- прогон за день — как 21:54 и 23:19, породившие дубли в старой схеме.
    -- Здесь это не дубль, а видимый факт.
    capture_count integer     NOT NULL DEFAULT 1,

    CONSTRAINT carpool_snapshot_pk PRIMARY KEY (telegram_id, snapshot_date),
    CONSTRAINT carpool_snapshot_max_6 CHECK (cardinality(passengers) <= 6)
);

-- С 12/11/2026 в машине шесть мест (models.MAX_PASSENGERS). Рабочая база
-- создана с carpool_snapshot_max_4: одна карточка с пятью пассажирами валила
-- весь вечерний снимок (одна транзакция), и день оставался без снимка.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'carpool_snapshot_max_4'
             AND conrelid = 'carpool_snapshot'::regclass) THEN
    ALTER TABLE carpool_snapshot DROP CONSTRAINT carpool_snapshot_max_4;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'carpool_snapshot_max_6'
                 AND conrelid = 'carpool_snapshot'::regclass) THEN
    ALTER TABLE carpool_snapshot ADD CONSTRAINT carpool_snapshot_max_6
      CHECK (cardinality(passengers) <= 6);
  END IF;
END $$;

CREATE INDEX IF NOT EXISTS carpool_snapshot_date_idx
    ON carpool_snapshot (snapshot_date);

-- Журнал прогонов: с первого дня видно, что захват отработал и что именно он
-- увидел. Без этого «снапшот не записался» опять обнаружится через месяц.
CREATE TABLE IF NOT EXISTS capture_run (
    id           bigserial   PRIMARY KEY,
    source       text        NOT NULL,
    started_at   timestamptz NOT NULL DEFAULT now(),
    finished_at  timestamptz,
    rows_read    integer     NOT NULL DEFAULT 0,
    rows_written integer     NOT NULL DEFAULT 0,
    rows_updated integer     NOT NULL DEFAULT 0,
    rows_skipped integer     NOT NULL DEFAULT 0,
    error        text
);

-- Часовой журнал карточек: строка пишется, только когда состав карточки
-- изменился (или водитель пропал из листа — тогда пустой список). Снимок
-- 21:05 — одна фотография в сутки; журнал показывает, что было между ними.
-- Решение пользователя 24.10: пассажир засчитывается за день, если стоял
-- в карточке хотя бы на одном часовом снимке этого дня (cardlog.py).
-- При склейке людей (merge_people) старые написания надо заменить и здесь,
-- как в carpool_snapshot, иначе они всплывут неопознанными.
CREATE TABLE IF NOT EXISTS card_log (
    id          bigserial   PRIMARY KEY,
    log_date    date        NOT NULL,   -- дата по Чикаго, как snapshot_date
    captured_at timestamptz NOT NULL DEFAULT now(),
    telegram_id bigint      NOT NULL,
    driver_name text        NOT NULL,
    passengers  text[]      NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS card_log_tg_idx ON card_log (telegram_id, captured_at DESC);
CREATE INDEX IF NOT EXISTS card_log_date_idx ON card_log (log_date);

-- ────────────────────────────────────────────────────────────────────────
-- Этап 2: нормализованная модель.
--
-- Решения, которые она реализует (гриль 05.10.2026):
--   • объект — отдельная сущность, а не суффикс в имени листа и не часть
--     значения смены («Meltech Day»). Новый объект = одна строка;
--   • смена — только day/night;
--   • у человека есть «текущий объект» для удобства и как тай-брейк, но
--     истина для доплат — факт присутствия за конкретный день;
--   • emp_uuid из tabeli хранится рядом, но ключом быть не может: бейджи
--     сканируют только на AMAZON, у остальных его нет.
-- ────────────────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS site (
    id         text        PRIMARY KEY,   -- AMAZON, MELTECH, COLUMBUS, BUFFALO
    name       text        NOT NULL,
    is_active  boolean     NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Псевдонимы в именах листов: «MELTEH», «Fluidstack TX», «CBUS». Держать их
-- в коде нельзя — новый объект тогда стоит правки кода и деплоя, а объекты
-- появляются чаще. Здесь новый объект это одна строка, заводится в админке.
ALTER TABLE site ADD COLUMN IF NOT EXISTS aliases text[] NOT NULL DEFAULT '{}';

-- Засев ТОЛЬКО на пустой таблице. Дальше справочником владеет администратор:
-- объекты переименовывают и объединяют (AMAZON стал TULANE), и повторный
-- засев при каждом старте бота воскрешал бы удалённые строки.
INSERT INTO site (id, name, aliases)
SELECT * FROM (VALUES
    ('AMAZON',     'Amazon',     ARRAY['AMAZON','AMZN']),
    ('MELTECH',    'Meltech',    ARRAY['MELTECH','MELTEH','MILTECH','MLT']),
    ('COLUMBUS',   'Columbus',   ARRAY['COLUMBUS','CLMB','CBUS']),
    ('BUFFALO',    'Buffalo',    ARRAY['BUFFALO','BUFF','BUF','BFLO'])
) AS seed(id, name, aliases)
WHERE NOT EXISTS (SELECT 1 FROM site);

-- Город объекта. Пассажир, который в этот день работал только в другом
-- городе, не мог ехать с водителем, и в сводке не засчитывается (решение
-- 12/09). Объекты одного города — Tulane и Meltech (Мемфис); у остальных
-- города нет, и объект сам себе город. Засев один раз, при появлении
-- колонки: дальше город, как и весь справочник, правит администратор.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = current_schema()
                     AND table_name = 'site' AND column_name = 'city') THEN
        ALTER TABLE site ADD COLUMN city text;
        UPDATE site SET city = 'Memphis' WHERE id IN ('TULANE', 'MELTECH');
    END IF;
END $$;

CREATE OR REPLACE FUNCTION site_city(p_site text)
RETURNS text LANGUAGE sql STABLE AS $$
    SELECT COALESCE((SELECT s.city FROM site s WHERE s.id = p_site), p_site)
$$;

-- Сколько пассажиров нужно, чтобы день засчитался в доплату. По умолчанию
-- два; объект может требовать больше (Childress — трое с 19.10.2026).
-- История, а не колонка в site: пересчёт прошлой недели должен идти по
-- правилу, которое действовало тогда, а не по сегодняшнему.
CREATE TABLE IF NOT EXISTS payout_rule (
    site_id        text    NOT NULL REFERENCES site(id),
    valid_from     date    NOT NULL,
    min_passengers integer NOT NULL CHECK (min_passengers BETWEEN 1 AND 4),
    PRIMARY KEY (site_id, valid_from)
);

-- Порог на объект и день. Одна функция на все правила сводки, чтобы
-- «два» не расползалось по запросам заново.
CREATE OR REPLACE FUNCTION min_passengers(p_site text, p_day date)
RETURNS integer LANGUAGE sql STABLE AS $$
    SELECT COALESCE((SELECT r.min_passengers FROM payout_rule r
                     WHERE r.site_id = p_site AND r.valid_from <= p_day
                     ORDER BY r.valid_from DESC LIMIT 1), 2)
$$;

CREATE TABLE IF NOT EXISTS person (
    id              bigserial   PRIMARY KEY,
    -- Ключ из tabeli. Есть не у всех, поэтому UNIQUE, но не NOT NULL.
    emp_uuid        text        UNIQUE,
    full_name       text        NOT NULL,
    -- Нормализованное имя: отсортированные токены в нижнем регистре.
    -- Ловит перестановку «Иванов Иван» / «Иван Иванов», на которой
    -- сопоставление по сырому имени регулярно разъезжалось.
    name_key        text        NOT NULL UNIQUE,
    shift           text        NOT NULL DEFAULT 'unknown'
                                CHECK (shift IN ('day', 'night', 'unknown')),
    -- Только у водителей: пассажиры ботом не пользуются.
    telegram_id     bigint      UNIQUE,
    -- Удобство и тай-брейк при конфликте, НЕ источник истины для доплат.
    current_site_id text        REFERENCES site(id),
    is_active       boolean     NOT NULL DEFAULT true,
    updated_at      timestamptz NOT NULL DEFAULT now()
);

-- Когда человек впервые появился. Без этого на вопрос «откуда взялись
-- 52 новых» ответить нечем: импорт трогает updated_at у всех строк сразу.
-- У записей, созданных до появления колонки, дата будет датой миграции.
ALTER TABLE person ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now();
-- С какой даты известен current_site_id (отметка табеля или перевод по списку).
-- Импорт старых табелей не возвращает человека на прежний объект (п.2, 12/10).
ALTER TABLE person ADD COLUMN IF NOT EXISTS site_since date;

CREATE INDEX IF NOT EXISTS person_site_idx ON person (current_site_id);
CREATE INDEX IF NOT EXISTS person_shift_idx ON person (shift);

-- Факт присутствия: кто, когда, на каком объекте. Именно это решает,
-- какому объекту засчитать день, — а не current_site_id.
CREATE TABLE IF NOT EXISTS presence (
    person_id  bigint      NOT NULL REFERENCES person(id) ON DELETE CASCADE,
    work_date  date        NOT NULL,
    site_id    text        NOT NULL REFERENCES site(id),
    source     text        NOT NULL,      -- 'timesheet:<лист>' | 'tabeli'
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (person_id, work_date, site_id)
);

-- Часы из ячейки табеля. Раньше ячейка читалась только как «был/не был»,
-- а само число выбрасывалось — при том, что в листах стоят настоящие
-- 11, 12, 10, 9, 8, и по ним считают «Total hours».
-- NULL означает «был, но часы не разобрались»: присутствие важнее числа,
-- и одна кривая ячейка не должна стирать факт выхода на работу.
ALTER TABLE presence ADD COLUMN IF NOT EXISTS hours numeric(5,2);

CREATE INDEX IF NOT EXISTS presence_date_idx ON presence (work_date);
CREATE INDEX IF NOT EXISTS presence_site_date_idx ON presence (site_id, work_date);

-- Журнал изменений. Append-only: ответ на вопрос «кто и когда это стёр»,
-- которого нам не хватало весь сентябрь.
CREATE TABLE IF NOT EXISTS audit_log (
    id         bigserial   PRIMARY KEY,
    happened_at timestamptz NOT NULL DEFAULT now(),
    actor      text        NOT NULL,      -- 'bot:<tg_id>' | 'import' | 'admin'
    action     text        NOT NULL,
    subject    text,
    details    jsonb
);

CREATE INDEX IF NOT EXISTS audit_log_time_idx ON audit_log (happened_at DESC);

-- Связь «кто кого вёз». Отсутствие этой таблицы было дырой: в сыром слое
-- пассажир — строка в массиве, ни с чем не связанная, поэтому любой вопрос
-- «а был ли он в тот день на объекте» требовал заново сопоставлять имена
-- нечётко. Ровно на этом проект уже обжёгся: Дайс 0.824 при пороге 0.82
-- склеил двух разных людей. Здесь пассажир — ссылка на person, и
-- сопоставление делается один раз, при импорте.
--
-- Два правила карпула жили только в Python (sheets.find_driver_for_passenger
-- и handlers.MAX_PASSENGERS). Здесь они становятся ограничениями, которые
-- нельзя обойти ни ботом, ни правкой в админке, ни кривым импортом.
CREATE TABLE IF NOT EXISTS carpool (
    ride_date    date     NOT NULL,
    driver_id    bigint   NOT NULL REFERENCES person(id) ON DELETE CASCADE,
    passenger_id bigint   NOT NULL REFERENCES person(id) ON DELETE CASCADE,
    -- Номера мест не выдумка: в листе это колонки Passenger1..6.
    seat         smallint NOT NULL CHECK (seat BETWEEN 1 AND 6),
    source       text     NOT NULL,   -- 'snapshot' | 'bot' | 'admin'
    created_at   timestamptz NOT NULL DEFAULT now(),

    -- Ключ БЕЗ водителя: у пассажира на дату может быть только одна строка,
    -- то есть только один водитель. Это и есть правило «уже записан
    -- к другому водителю», но теперь его невозможно нарушить.
    CONSTRAINT carpool_pk PRIMARY KEY (ride_date, passenger_id),
    -- Вместимость как уникальность: седьмому пассажиру некуда сесть,
    -- все шесть номеров заняты. Без триггеров и счётчиков.
    CONSTRAINT carpool_seat_uniq UNIQUE (ride_date, driver_id, seat),
    CONSTRAINT carpool_not_self CHECK (driver_id <> passenger_id)
);

-- 12/11/2026: шесть мест вместо четырёх (Suburban и минивэны на пять-шесть
-- человек). Рабочая база создана с CHECK (seat BETWEEN 1 AND 4) — расширяем
-- один раз, при старте; дальше условие ложно и блок ничего не делает.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint
               WHERE conname = 'carpool_seat_check'
                 AND conrelid = 'carpool'::regclass
                 AND pg_get_constraintdef(oid) LIKE '%<= 4)%') THEN
        ALTER TABLE carpool DROP CONSTRAINT carpool_seat_check;
        ALTER TABLE carpool ADD CONSTRAINT carpool_seat_check CHECK (seat BETWEEN 1 AND 6);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS carpool_driver_date_idx ON carpool (driver_id, ride_date);
CREATE INDEX IF NOT EXISTS carpool_date_idx ON carpool (ride_date);

-- ────────────────────────────────────────────────────────────────────────
-- Вьюхи для ручного разбора в админке.
--
-- Нужны потому, что сырые таблицы читаются плохо: passengers лежит
-- массивом и в гриде выглядит как {Иванов,Петров}, а вопросы у
-- администратора совсем другие — «с кем ездил этот человек», «кто
-- записан дважды», «кого нет в ростере». CREATE OR REPLACE —
-- пересоздаются при каждом старте бота вместе со схемой.
-- ────────────────────────────────────────────────────────────────────────
CREATE OR REPLACE VIEW v_carpool_day AS
SELECT s.snapshot_date            AS дата,
       s.driver_name              AS водитель,
       s.shift_raw                AS смена,
       -- Колонка Site в листе хранит ШТАТ водителя (tn, ga, ca, ny),
       -- а не объект. Объект берётся из присутствия — см. v_credit_day.
       s.site_raw                 AS штат,
       s.passengers[1]            AS пассажир_1,
       s.passengers[2]            AS пассажир_2,
       s.passengers[3]            AS пассажир_3,
       s.passengers[4]            AS пассажир_4,
       cardinality(s.passengers)  AS занято_мест,
       cardinality(s.passengers) >= 2 AS хватает_для_зачёта,
       s.telegram_id              AS водитель_tg
FROM carpool_snapshot s;

-- «С кем ездил этот человек» — вопрос, который задаётся чаще всего.
CREATE OR REPLACE VIEW v_passenger_rides AS
SELECT s.snapshot_date AS дата,
       p               AS пассажир,
       s.driver_name   AS водитель,
       s.shift_raw     AS смена,
       s.site_raw      AS штат,
       s.telegram_id   AS водитель_tg
FROM carpool_snapshot s, unnest(s.passengers) p;

-- Нормализованное имя: отсортированные слова в нижнем регистре. Тот же
-- принцип, что в person.name_key, — иначе «Akmal Shah» и «Shah Akmal»
-- выглядят как разные люди.
CREATE OR REPLACE VIEW v_name_key AS
SELECT s.snapshot_date AS дата, s.driver_name AS водитель, p AS написание,
       (SELECT string_agg(w, ' ' ORDER BY w)
        FROM unnest(string_to_array(lower(btrim(p)), ' ')) w WHERE w <> '') AS ключ
FROM carpool_snapshot s, unnest(s.passengers) p;

-- Один человек у двух водителей в один день.
CREATE OR REPLACE VIEW v_conflicts AS
SELECT дата, ключ AS имя_нормализованное,
       string_agg(DISTINCT написание, ' / ') AS написания,
       string_agg(DISTINCT водитель, ' | ')  AS водители,
       count(DISTINCT водитель)              AS сколько_водителей
FROM v_name_key GROUP BY дата, ключ HAVING count(DISTINCT водитель) > 1;

-- Пассажиры, которых нет в ростере.
CREATE OR REPLACE VIEW v_unknown_passengers AS
SELECT n.написание AS имя, count(DISTINCT n.дата) AS дней,
       min(n.дата) AS с, max(n.дата) AS по
FROM v_name_key n LEFT JOIN person pe ON pe.name_key = n.ключ
WHERE pe.id IS NULL GROUP BY n.написание;

-- Правило доплат целиком: водитель отмечен в табеле И пассажиров не меньше
-- порога объекта (два; Childress с 19.10 — три). Объект здесь текущий,
-- точный по дню — в сводке. Присутствие пассажиров не учитывается — решение 06.10.
CREATE OR REPLACE VIEW v_credit_day AS
SELECT c.ride_date   AS дата,
       d.full_name   AS водитель,
       d.current_site_id AS объект,
       count(*)      AS пассажиров,
       EXISTS (SELECT 1 FROM presence pr
               WHERE pr.person_id = c.driver_id AND pr.work_date = c.ride_date)
                     AS отмечен_в_табеле,
       count(*) >= min_passengers(d.current_site_id, c.ride_date)
         AND EXISTS (SELECT 1 FROM presence pr
               WHERE pr.person_id = c.driver_id AND pr.work_date = c.ride_date)
                     AS день_засчитан
FROM carpool c JOIN person d ON d.id = c.driver_id
GROUP BY c.ride_date, c.driver_id, d.full_name, d.current_site_id;

-- Правки к выплатам водителям: дни, доплачиваемые сверх недельной сводки.
-- Переносятся из листа «правки» таблицы ВОДИЛЫ (зелёная строка = оплачено); портал читает.
CREATE TABLE IF NOT EXISTS payout_fix (
    id           bigserial PRIMARY KEY,
    driver_name  text NOT NULL,
    driver_key   text NOT NULL,
    person_id    bigint REFERENCES person(id) ON DELETE SET NULL,
    period       text NOT NULL,
    period_start date,
    period_end   date,
    days_text    text NOT NULL,
    days         integer,
    sheet_row    integer,
    added_at     timestamptz,
    added_how    text NOT NULL CHECK (added_how IN ('import','restored','unknown')),
    paid         boolean NOT NULL DEFAULT false,
    paid_at      timestamptz,
    removed_at   timestamptz,
    imported_at  timestamptz NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS payout_fix_key_idx   ON payout_fix (driver_key);
CREATE INDEX IF NOT EXISTS payout_fix_added_idx ON payout_fix (added_at);

-- Кого водителям вписывать нельзя без разрешения админа (11/27: в карточках
-- неделями держали людей, которые не работают, и вписывали их снова через
-- минуты после открепления). Ключ — name_key, а не person.id: запрет должен
-- пережить склейку записей (/db_merge) и любой порядок слов в имени.
-- Снять — /allow; история запретов и разрешений — в audit_log.
CREATE TABLE IF NOT EXISTS passenger_block (
    name_key    text        PRIMARY KEY,
    full_name   text        NOT NULL,
    reason      text        NOT NULL DEFAULT '',
    blocked_by  text        NOT NULL DEFAULT '',
    blocked_at  timestamptz NOT NULL DEFAULT now()
);

-- Открепление админом (п.5 недочётов, 12/10): водитель вписывал открепленного
-- пассажира обратно через 1–2 часа (7 пар за 31 день). Пара «водитель —
-- пассажир» держится, пока админ не разрешит (/allow <имя>); другие водители
-- вписывают этого человека как обычно. Ключ водителя — telegram_id (с ним
-- приходит запрос), пассажира — name_key, как у passenger_block.
CREATE TABLE IF NOT EXISTS unlink_hold (
    driver_tg   bigint      NOT NULL,
    name_key    text        NOT NULL,
    full_name   text        NOT NULL,
    held_by     text        NOT NULL DEFAULT '',
    held_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (driver_tg, name_key)
);

-- Поездки, которые админ снял, а пересборка из снимков не должна вернуть
-- (п.18 недочётов, 12/27). Импорт табеля удаляет все строки snapshot и
-- собирает их заново из карточек — удалённая вручную строка возвращалась.
-- Исключение действует на тройку (дата, пассажир, водитель): у другого
-- водителя в тот же день пассажир засчитывается как обычно.
CREATE TABLE IF NOT EXISTS carpool_exclusion (
    ride_date    date        NOT NULL,
    passenger_id bigint      NOT NULL REFERENCES person(id) ON DELETE CASCADE,
    driver_id    bigint      NOT NULL REFERENCES person(id) ON DELETE CASCADE,
    excluded_by  text        NOT NULL DEFAULT '',
    reason       text        NOT NULL DEFAULT '',
    excluded_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (ride_date, passenger_id, driver_id)
);

-- ────────────────────────────────────────────────────────────────────────
-- Отели (12/29). Кто где живёт — из таблицы «Hotels Brownsville»: лист
-- Hotels, отели блоками по 9 колонок (# | название и адрес | type | room # |
-- dates | status | car | notes), комната — две строки, во второй второй
-- жилец. Нужно для поиска машины по отелю: соседи по отелю и смене —
-- первые кандидаты ехать вместе. Лист правят руками каждый день, поэтому
-- база держит копию с историей, а не ходит в лист на каждое нажатие.
-- ────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS hotel (
    id         bigserial   PRIMARY KEY,
    site_id    text        REFERENCES site(id),
    name       text        NOT NULL,
    address    text        NOT NULL DEFAULT '',
    city       text        NOT NULL DEFAULT '',
    -- Соседние отели — один район: в Harlingen три отеля стоят рядом
    -- (4317/4319/4401 S Expressway 83), на South Padre четыре на Padre Blvd.
    -- Поиск идёт сначала по отелю, потом по району. Район задаёт админ;
    -- пустой — отель сам себе район.
    area       text        NOT NULL DEFAULT '',
    -- Заголовки блока в листе (нормализованные): по ним импорт узнаёт отель,
    -- даже если в шапке поправили адрес или пробелы.
    aliases    text[]      NOT NULL DEFAULT '{}',
    is_active  boolean     NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (name, address)
);

-- Короткая подпись кнопки выбора отеля («Candlewood · Harlingen»): полные
-- названия на телефоне обрезаются, и два Americas Best Value Inn выглядят
-- одинаково. Пусто — подпись строится из названия и города
-- (db.hotels.default_label); заданную руками импорт не трогает.
ALTER TABLE hotel ADD COLUMN IF NOT EXISTS label text NOT NULL DEFAULT '';

-- Каждая синхронизация листа — строка: «откуда взялось проживание» и
-- «сколько имён не сопоставилось» видно без логов Railway.
CREATE TABLE IF NOT EXISTS hotel_import_run (
    id          bigserial   PRIMARY KEY,
    source      text        NOT NULL,
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    hotels      integer     NOT NULL DEFAULT 0,
    stays       integer     NOT NULL DEFAULT 0,
    matched     integer     NOT NULL DEFAULT 0,
    unmatched   integer     NOT NULL DEFAULT 0,
    error       text,
    actor       text        NOT NULL DEFAULT ''
);

-- Одна строка — один жилец одной брони. Номера комнат повторяются (жильцы
-- сменяют друг друга по датам), у части броней номера нет, поэтому ключ —
-- отель + имя + комната + даты как в листе. Даты в листе бывают кривыми
-- («12/00-01/10», «12/06-12/05»): сырая строка хранится всегда, check_in /
-- check_out — только если разобрались. Строка, пропавшая из листа, не
-- удаляется, а получает is_current = false: споры «жили вместе с 12/24»
-- разбираются по истории.
CREATE TABLE IF NOT EXISTS hotel_stay (
    id           bigserial   PRIMARY KEY,
    hotel_id     bigint      NOT NULL REFERENCES hotel(id),
    room         text        NOT NULL DEFAULT '',
    room_type    text        NOT NULL DEFAULT '',
    -- Имя как в листе («ISNATOV NAVID», «Odil Yusupov dad») и ключ того же
    -- вида, что person.name_key, — после чистки приписок.
    raw_name     text        NOT NULL,
    name_key     text        NOT NULL,
    person_id    bigint      REFERENCES person(id) ON DELETE SET NULL,
    -- key — совпал name_key; map — по hotel_name_map; manual — поставил админ.
    match_method text        NOT NULL DEFAULT 'none'
                             CHECK (match_method IN ('key', 'map', 'manual', 'none')),
    dates_raw    text        NOT NULL DEFAULT '',
    check_in     date,
    check_out    date,
    status       text        NOT NULL DEFAULT 'unknown'
                             CHECK (status IN ('active', 'upcoming', 'canceled', 'unknown')),
    has_car      boolean,
    notes        text        NOT NULL DEFAULT '',
    -- Ячейка первой строки комнаты в последнем импорте (например «J12»):
    -- соседи по комнате — одинаковый booking_ref. Меняется, когда в лист
    -- вставляют строки, поэтому в ключ не входит.
    booking_ref  text        NOT NULL DEFAULT '',
    slot         smallint    NOT NULL DEFAULT 1,
    source_cell  text        NOT NULL DEFAULT '',
    is_current   boolean     NOT NULL DEFAULT true,
    first_run_id bigint      REFERENCES hotel_import_run(id),
    last_run_id  bigint      REFERENCES hotel_import_run(id),
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (hotel_id, name_key, room, dates_raw)
);
CREATE INDEX IF NOT EXISTS hotel_stay_person_idx ON hotel_stay (person_id) WHERE is_current;
CREATE INDEX IF NOT EXISTS hotel_stay_hotel_idx ON hotel_stay (hotel_id) WHERE is_current;
CREATE INDEX IF NOT EXISTS hotel_stay_key_idx ON hotel_stay (name_key);

-- Имена из листа отелей, которые не совпали с person сами («ISNATOV NAVID»
-- при Ismatov Navid в табеле). Админ сопоставляет один раз — следующие
-- импорты берут отсюда. person_id NULL — «не сотрудник, не сопоставлять».
CREATE TABLE IF NOT EXISTS hotel_name_map (
    name_key  text        PRIMARY KEY,
    raw_name  text        NOT NULL,
    person_id bigint      REFERENCES person(id) ON DELETE CASCADE,
    mapped_by text        NOT NULL DEFAULT '',
    mapped_at timestamptz NOT NULL DEFAULT now()
);

-- Живая ли бронь на дату. Продления в листе не отмечают: на 12/29 у 52
-- жильцов (почти все Candlewood, «11/29-12/14») статус Active, а выезд прошёл,
-- и 43 из них в этот день ездили в карточках. Поэтому у Active дата выезда —
-- не конец: бронь живёт ещё 21 день, пока админ не поправит лист (такие
-- брони каждый день идут ему в отчёт). У остальных статусов решают даты.
CREATE OR REPLACE FUNCTION stay_is_live(s hotel_stay, p_day date)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT s.is_current AND s.status <> 'canceled'
       AND (s.check_in IS NULL OR s.check_in <= p_day)
       AND (s.check_out IS NULL
            OR s.check_out >= p_day - CASE WHEN s.status = 'active' THEN 21 ELSE 0 END)
$$;

-- Где человек живёт на дату: живая бронь с самым поздним заездом
-- (переехал — новая бронь). Дату передаёт бот (местную): сервер в UTC.
CREATE OR REPLACE FUNCTION person_stay(p_person bigint, p_day date)
RETURNS SETOF hotel_stay LANGUAGE sql STABLE AS $$
    SELECT s.* FROM hotel_stay s
    WHERE s.person_id = p_person AND stay_is_live(s, p_day)
    ORDER BY s.check_in DESC NULLS LAST, s.id DESC
    LIMIT 1
$$;

-- Соседи для поиска машины: кто живёт на дату рядом с человеком.
-- rank 1 — та же комната, 2 — тот же отель, 3 — другой отель того же района.
-- Смену, «уже у водителя» и запреты бот проверяет сам: ему нужно не только
-- отсеять человека, но и объяснить почему. Номер комнаты — для админа,
-- людям его не показываем.
CREATE OR REPLACE FUNCTION hotel_neighbors(p_person bigint, p_day date)
RETURNS TABLE (person_id bigint, full_name text, shift text,
               hotel_id bigint, room text, rank integer)
LANGUAGE sql STABLE AS $$
    WITH me AS (
        SELECT s.hotel_id, s.booking_ref, NULLIF(h.area, '') AS area
        FROM person_stay(p_person, p_day) s JOIN hotel h ON h.id = s.hotel_id
    ), cur AS (
        SELECT DISTINCT ON (s.person_id) s.person_id, s.hotel_id, s.room, s.booking_ref
        FROM hotel_stay s
        WHERE s.person_id IS NOT NULL AND s.person_id <> p_person
          AND stay_is_live(s, p_day)
        ORDER BY s.person_id, s.check_in DESC NULLS LAST, s.id DESC
    )
    SELECT c.person_id, p.full_name, p.shift, c.hotel_id, c.room,
           CASE WHEN c.hotel_id = me.hotel_id AND me.booking_ref <> ''
                     AND c.booking_ref = me.booking_ref THEN 1
                WHEN c.hotel_id = me.hotel_id THEN 2
                ELSE 3 END AS rank
    FROM cur c
    JOIN person p ON p.id = c.person_id
    JOIN hotel oh ON oh.id = c.hotel_id
    CROSS JOIN me
    WHERE c.hotel_id = me.hotel_id OR (me.area IS NOT NULL AND oh.area = me.area)
    ORDER BY rank, p.full_name
$$;

-- Кто стоит за Telegram-аккаунтом, если он не водитель. person.telegram_id
-- ведёт импорт листа drivers, поэтому привязка пассажира — отдельно. Бот
-- привязывает только после проверки: человек сам выбирает свой отель, и он
-- совпал с бронью (hotel_check), пришёл по QR-ссылке своего отеля (deeplink),
-- поделился номером (contact) или привязал админ. Один аккаунт — один
-- человек и наоборот: чужим именем нельзя открыть чужой отель и соседей.
-- Отозванная привязка остаётся строкой — видно, кто кем назывался.
CREATE TABLE IF NOT EXISTS tg_link (
    id           bigserial   PRIMARY KEY,
    telegram_id  bigint      NOT NULL,
    person_id    bigint      NOT NULL REFERENCES person(id) ON DELETE CASCADE,
    method       text        NOT NULL
                             CHECK (method IN ('hotel_check', 'deeplink', 'contact', 'admin')),
    confirmed_at timestamptz NOT NULL DEFAULT now(),
    confirmed_by text        NOT NULL DEFAULT '',
    revoked_at   timestamptz,
    revoked_by   text        NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS tg_link_tg_live ON tg_link (telegram_id) WHERE revoked_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS tg_link_person_live ON tg_link (person_id) WHERE revoked_at IS NULL;

-- Попытки назваться: для лимитов (не больше 3 разных имён и 2 промахов с
-- отелем за сутки) и чтобы админ видел, кто кем пытался назваться.
CREATE TABLE IF NOT EXISTS tg_link_attempt (
    id          bigserial   PRIMARY KEY,
    telegram_id bigint      NOT NULL,
    person_id   bigint      REFERENCES person(id) ON DELETE SET NULL,
    typed       text        NOT NULL DEFAULT '',
    result      text        NOT NULL
                            CHECK (result IN ('confirmed', 'wrong_hotel', 'not_me',
                                              'not_found', 'conflict', 'limit', 'shown')),
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS tg_link_attempt_tg_idx ON tg_link_attempt (telegram_id, created_at);

-- «🙋 Попроситься» (12/29): пассажир из отеля просит водителя своей смены
-- взять его в машину, водитель отвечает «✅ Добавить» / «❌ Отказать» одним
-- нажатием. Запрос живёт 24 часа, водителю одно напоминание через 6 часов.
-- Лимиты (в db/hotels.py): 2 в ожидании, 5 в сутки, к отказавшему водителю —
-- через 7 дней. Закрытые запросы не удаляются: видно, кто кого просил.
CREATE TABLE IF NOT EXISTS ride_request (
    id                bigserial   PRIMARY KEY,
    passenger_id      bigint      NOT NULL REFERENCES person(id) ON DELETE CASCADE,
    passenger_tg      bigint      NOT NULL,
    driver_id         bigint      NOT NULL REFERENCES person(id) ON DELETE CASCADE,
    driver_tg         bigint      NOT NULL,
    status            text        NOT NULL DEFAULT 'pending'
                                  CHECK (status IN ('pending', 'accepted', 'declined',
                                                    'expired', 'canceled', 'failed')),
    driver_message_id bigint,
    created_at        timestamptz NOT NULL DEFAULT now(),
    reminded_at       timestamptz,
    answered_at       timestamptz
);
-- Один открытый запрос на пару: второе нажатие не плодит дубли.
CREATE UNIQUE INDEX IF NOT EXISTS ride_request_open
    ON ride_request (passenger_id, driver_id) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS ride_request_passenger_idx ON ride_request (passenger_id, created_at);
CREATE INDEX IF NOT EXISTS ride_request_pending_idx ON ride_request (created_at) WHERE status = 'pending';

-- ────────────────────────────────────────────────────────────────────────
-- Новички из Табеля (12/31). Кого синхронизация не добавила сама: имя похоже
-- на уже записанного человека или в Табеле два активных с одним именем.
-- В админ-чат каждый уходит один раз (notified_at). decision — ответ админа:
-- add — добавить, несмотря на похожего; skip — не добавлять и не напоминать.
-- ────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS tabeli_hold (
    emp_uuid    text        PRIMARY KEY,
    name        text        NOT NULL,
    reason      text        NOT NULL,
    candidates  text[]      NOT NULL DEFAULT '{}',
    first_seen  timestamptz NOT NULL DEFAULT now(),
    notified_at timestamptz,
    decision    text        CHECK (decision IN ('add', 'skip'))
);
