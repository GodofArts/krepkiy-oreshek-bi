-- SQL-витрины (Single Source of Truth) для базы «Крепкий Орешек» (2015–2024+)

DROP VIEW IF EXISTS v_yearly_kpi;
DROP VIEW IF EXISTS v_monthly_kpi;
DROP VIEW IF EXISTS v_prepayment_yearly;
DROP VIEW IF EXISTS v_client_summary;
DROP VIEW IF EXISTS v_client_yearly;
DROP VIEW IF EXISTS v_dq_summary;
DROP VIEW IF EXISTS v_duplicates_audit;
DROP VIEW IF EXISTS v_reconciliation;
DROP VIEW IF EXISTS v_product_doors;
DROP VIEW IF EXISTS v_product_finishes;
DROP VIEW IF EXISTS v_product_locks;
DROP VIEW IF EXISTS v_geography_districts;
DROP VIEW IF EXISTS v_geography_streets;
DROP VIEW IF EXISTS v_entity_channel_kpi;
DROP VIEW IF EXISTS v_payment_terms_summary;
DROP VIEW IF EXISTS v_reserved_contracts;

-- 1. Годовая аналитика (Grain: 1 строка = 1 год; включает is_partial_year + Structural Break флаги data_scope / is_comparable_yoy)
CREATE VIEW v_yearly_kpi AS
WITH raw_stats AS (
    SELECT
        source_year AS year,
        COUNT(*) AS raw_non_empty_rows,
        SUM(CASE WHEN row_type = 'subtotal' THEN 1 ELSE 0 END) AS subtotal_rows,
        SUM(CASE WHEN row_type = 'note' THEN 1 ELSE 0 END) AS note_rows,
        SUM(CASE WHEN row_type = 'order_item' AND is_exact_duplicate = 1 THEN 1 ELSE 0 END) AS exact_duplicate_rows,
        ROUND(SUM(CASE WHEN row_type = 'order_item' AND is_exact_duplicate = 1 THEN COALESCE(amount_rub, 0) ELSE 0 END), 2) AS duplicate_revenue_excluded,
        SUM(CASE WHEN row_type = 'order_item' AND is_exact_duplicate = 0 THEN 1 ELSE 0 END) AS clean_items
    FROM raw_rows
    GROUP BY source_year
),
order_stats AS (
    SELECT
        source_year AS year,
        COUNT(DISTINCT order_month) AS months_covered,
        CASE WHEN COUNT(DISTINCT order_month) < 12 THEN 1 ELSE 0 END AS is_partial_year,
        COUNT(*) AS orders_count,
        COUNT(DISTINCT client_id) AS unique_clients,
        SUM(CASE WHEN client_type = 'B2B' THEN 1 ELSE 0 END) AS b2b_orders,
        SUM(CASE WHEN client_type = 'B2C' THEN 1 ELSE 0 END) AS b2c_orders,
        ROUND(SUM(COALESCE(total_amount, 0)), 2) AS total_revenue,
        ROUND(AVG(CASE WHEN total_amount > 0 THEN total_amount END), 2) AS avg_order_check,
        ROUND(AVG(CASE WHEN lead_time_days BETWEEN 0 AND 180 THEN lead_time_days END), 1) AS avg_lead_days,
        ROUND(SUM(CASE WHEN payment_channel IN ('cash', 'cash_direct_cashbox') THEN COALESCE(total_amount, 0) ELSE 0 END), 2) AS cash_revenue,
        ROUND(SUM(CASE WHEN payment_channel = 'cash_direct_cashbox' THEN COALESCE(total_amount, 0) ELSE 0 END), 2) AS direct_cashbox_revenue,
        ROUND(SUM(CASE WHEN payment_channel = 'cashless' THEN COALESCE(total_amount, 0) ELSE 0 END), 2) AS cashless_revenue,
        SUM(CASE WHEN payment_channel IN ('cash', 'cash_direct_cashbox') THEN 1 ELSE 0 END) AS cash_orders_cnt,
        SUM(CASE WHEN payment_channel = 'cashless' THEN 1 ELSE 0 END) AS cashless_orders_cnt,
        SUM(CASE WHEN payment_channel = 'legacy_mixed' THEN 1 ELSE 0 END) AS legacy_orders_cnt
    FROM orders
    GROUP BY source_year
),
scoped AS (
    SELECT
        r.year,
        COALESCE(o.months_covered, 0) AS months_covered,
        COALESCE(o.is_partial_year, 0) AS is_partial_year,
        r.raw_non_empty_rows,
        r.subtotal_rows,
        r.exact_duplicate_rows,
        r.clean_items,
        COALESCE(o.orders_count, 0) AS orders_count,
        COALESCE(o.unique_clients, 0) AS unique_clients,
        COALESCE(o.b2b_orders, 0) AS b2b_orders,
        COALESCE(o.b2c_orders, 0) AS b2c_orders,
        COALESCE(o.total_revenue, 0) AS total_revenue,
        COALESCE(o.avg_order_check, 0) AS avg_order_check,
        ROUND(COALESCE(o.total_revenue, 0) / NULLIF(r.clean_items, 0), 2) AS avg_item_price,
        COALESCE(o.avg_lead_days, 0) AS avg_lead_days,
        r.duplicate_revenue_excluded,
        COALESCE(o.cash_revenue, 0) AS cash_revenue,
        COALESCE(o.direct_cashbox_revenue, 0) AS direct_cashbox_revenue,
        COALESCE(o.cashless_revenue, 0) AS cashless_revenue,
        CASE
            WHEN COALESCE(o.cash_orders_cnt, 0) > 0 AND COALESCE(o.cashless_orders_cnt, 0) > 0 THEN 'cash_and_cashless'
            WHEN COALESCE(o.cashless_orders_cnt, 0) > 0 THEN 'cashless_only'
            WHEN COALESCE(o.cash_orders_cnt, 0) > 0 THEN 'cash_only'
            WHEN COALESCE(o.legacy_orders_cnt, 0) > 0 AND COALESCE(o.b2b_orders, 0) = 0 AND r.year >= 2021 THEN 'cash_only_suspected'
            ELSE 'legacy_mixed'
        END AS data_scope
    FROM raw_stats r
    LEFT JOIN order_stats o ON o.year = r.year
),
with_prev AS (
    SELECT
        s.*,
        LAG(s.data_scope) OVER (ORDER BY s.year) AS prev_data_scope,
        LAG(s.is_partial_year) OVER (ORDER BY s.year) AS prev_is_partial
    FROM scoped s
)
SELECT
    year,
    months_covered,
    is_partial_year,
    raw_non_empty_rows,
    subtotal_rows,
    exact_duplicate_rows,
    clean_items,
    orders_count,
    unique_clients,
    b2b_orders,
    b2c_orders,
    total_revenue,
    avg_order_check,
    avg_item_price,
    avg_lead_days,
    duplicate_revenue_excluded,
    cash_revenue,
    direct_cashbox_revenue,
    cashless_revenue,
    data_scope,
    CASE
        WHEN is_partial_year = 1 THEN 0
        WHEN prev_data_scope IS NULL THEN 1
        WHEN prev_is_partial = 1 THEN 0
        WHEN data_scope != prev_data_scope THEN 0
        ELSE 1
    END AS is_comparable_yoy,
    CASE
        WHEN is_partial_year = 1 THEN 'Неполный год (' || months_covered || ' мес.) — сравнивать только по совпадающим месяцам'
        WHEN data_scope = 'cash_and_cashless' AND prev_data_scope IN ('cash_only_suspected', 'cash_only', 'legacy_mixed')
            THEN 'Добавлен Безнал — сравнивать с прошлыми годами отдельно по НАЛ'
        WHEN data_scope = 'cash_only_suspected' AND prev_data_scope = 'legacy_mixed'
            THEN 'В файле 0 B2B-заказов (вероятно, учёт юрлиц вынесен отдельно)'
        WHEN prev_is_partial = 1 THEN 'Предыдущий год неполный — сравнивать с последним полным годом'
        ELSE 'Сопоставим'
    END AS comparability_note
FROM with_prev
ORDER BY year;

-- 2. Помесячная аналитика (месяц/год, заказы, клиенты, выручка, средний чек, предоплата)
CREATE VIEW v_monthly_kpi AS
SELECT
    source_year AS year,
    order_month AS month,
    printf('%04d-%02d', source_year, order_month) AS year_month,
    COUNT(*) AS orders_count,
    COUNT(DISTINCT client_id) AS unique_clients,
    SUM(items_count) AS items_count,
    ROUND(SUM(COALESCE(total_amount, 0)), 2) AS total_revenue,
    ROUND(AVG(CASE WHEN total_amount > 0 THEN total_amount END), 2) AS avg_order_check,
    ROUND(SUM(COALESCE(total_prepay, 0)), 2) AS total_prepay,
    ROUND(
        100.0 * SUM(CASE WHEN total_prepay > 0 AND total_amount > 0 THEN total_prepay ELSE 0 END)
        / NULLIF(SUM(CASE WHEN total_prepay > 0 AND total_amount > 0 THEN total_amount ELSE 0 END), 0),
        1
    ) AS prepay_share_pct
FROM orders
WHERE order_month IS NOT NULL
GROUP BY source_year, order_month
ORDER BY source_year, order_month;

-- 3. Аналитика доли предоплаты по годам (честно на уровне договоров)
CREATE VIEW v_prepayment_yearly AS
SELECT
    source_year AS year,
    COUNT(*) AS total_orders,
    SUM(CASE WHEN total_prepay > 0 THEN 1 ELSE 0 END) AS orders_with_prepay,
    ROUND(100.0 * SUM(CASE WHEN total_prepay > 0 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS prepay_coverage_pct,
    ROUND(SUM(COALESCE(total_amount, 0)), 2) AS total_revenue,
    ROUND(SUM(CASE WHEN total_prepay > 0 THEN COALESCE(total_amount, 0) ELSE 0 END), 2) AS revenue_with_prepay,
    ROUND(SUM(COALESCE(total_prepay, 0)), 2) AS total_prepay,
    ROUND(
        100.0 * SUM(CASE WHEN total_prepay > 0 AND total_amount > 0 THEN total_prepay ELSE 0 END)
        / NULLIF(SUM(CASE WHEN total_prepay > 0 AND total_amount > 0 THEN total_amount ELSE 0 END), 0),
        1
    ) AS avg_prepay_share_pct,
    ROUND(100.0 * SUM(COALESCE(total_prepay, 0)) / NULLIF(SUM(COALESCE(total_amount, 0)), 0), 1) AS prepay_of_all_revenue_pct,
    SUM(CASE WHEN total_amount > 0 AND total_prepay > total_amount THEN 1 ELSE 0 END) AS prepay_gt_order_anomalies
FROM orders
GROUP BY source_year
ORDER BY source_year;

-- 4. Клиентская аналитика (Grain: 1 строка = 1 сегмент; взвешенный средний чек = SUM/SUM, не AVG of AVG)
CREATE VIEW v_client_summary AS
SELECT
    client_type,
    COUNT(*) AS unique_clients,
    SUM(CASE WHEN orders_count >= 2 THEN 1 ELSE 0 END) AS repeat_clients,
    ROUND(100.0 * SUM(CASE WHEN orders_count >= 2 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS repeat_rate_pct,
    SUM(orders_count) AS total_orders,
    ROUND(SUM(total_spent), 2) AS total_revenue,
    ROUND(AVG(total_spent), 2) AS avg_ltv,
    ROUND(SUM(total_spent) / NULLIF(SUM(orders_count), 0), 2) AS weighted_avg_order_check
FROM clients
GROUP BY client_type
ORDER BY total_revenue DESC;

-- 5. Клиенты по годам (новые vs повторные относительно прошлых лет)
CREATE VIEW v_client_yearly AS
SELECT
    o.source_year AS year,
    COUNT(DISTINCT o.client_id) AS active_clients,
    COUNT(DISTINCT CASE WHEN c.first_year = o.source_year THEN o.client_id END) AS new_clients,
    COUNT(DISTINCT CASE WHEN c.first_year < o.source_year THEN o.client_id END) AS returning_clients,
    ROUND(
        100.0 * COUNT(DISTINCT CASE WHEN c.first_year < o.source_year THEN o.client_id END)
        / NULLIF(COUNT(DISTINCT o.client_id), 0),
        1
    ) AS returning_share_pct
FROM orders o
JOIN clients c ON c.client_id = o.client_id
GROUP BY o.source_year
ORDER BY o.source_year;

-- 6. Сводка проблем качества данных (DQ Audit)
CREATE VIEW v_dq_summary AS
SELECT
    issue_code,
    severity,
    COUNT(*) AS occurrences,
    COUNT(DISTINCT source_year) AS years_affected,
    MIN(source_year) AS first_year,
    MAX(source_year) AS last_year
FROM dq_issues
GROUP BY issue_code, severity
ORDER BY occurrences DESC;

-- 7. Аудит полных дублей (чтобы проверить каждую исключённую строку)
CREATE VIEW v_duplicates_audit AS
SELECT
    source_year AS year,
    source_file,
    excel_row,
    order_date,
    contract_norm,
    amount_rub,
    prepay_rub,
    duplicate_of_row
FROM raw_rows
WHERE row_type = 'order_item' AND is_exact_duplicate = 1
ORDER BY source_year, excel_row;

-- 8. Сверка с сырыми Excel-итогами (проверка, сколько бы «наврала» наивная сумма)
CREATE VIEW v_reconciliation AS
SELECT
    source_year AS year,
    ROUND(SUM(COALESCE(amount_rub, 0)), 2) AS naive_raw_sum_with_subtotals_and_dups,
    ROUND(SUM(CASE WHEN row_type = 'subtotal' THEN COALESCE(amount_rub, 0) ELSE 0 END), 2) AS excluded_subtotals_sum,
    ROUND(SUM(CASE WHEN row_type = 'order_item' AND is_exact_duplicate = 1 THEN COALESCE(amount_rub, 0) ELSE 0 END), 2) AS excluded_exact_dups_sum,
    ROUND(SUM(CASE WHEN row_type = 'order_item' AND is_exact_duplicate = 0 THEN COALESCE(amount_rub, 0) ELSE 0 END), 2) AS clean_ssot_revenue
FROM raw_rows
GROUP BY source_year
ORDER BY source_year;

-- 9. Продуктовая аналитика: серии / толщины дверей
CREATE VIEW v_product_doors AS
WITH total AS (
    SELECT COUNT(*) AS all_cnt
    FROM raw_rows
    WHERE row_type = 'order_item' AND is_exact_duplicate = 0
)
SELECT
    door_series,
    COUNT(*) AS items_count,
    ROUND(100.0 * COUNT(*) / NULLIF((SELECT all_cnt FROM total), 0), 1) AS share_pct,
    ROUND(SUM(COALESCE(amount_rub, 0)), 2) AS total_revenue,
    ROUND(AVG(CASE WHEN amount_rub > 0 THEN amount_rub END), 2) AS avg_price,
    SUM(is_fireproof) AS fireproof_cnt,
    SUM(has_thermo) AS thermo_cnt
FROM raw_rows
WHERE row_type = 'order_item' AND is_exact_duplicate = 0
GROUP BY door_series
ORDER BY items_count DESC;

-- 10. Продуктовая аналитика: популярные наружные и внутренние отделки
CREATE VIEW v_product_finishes AS
SELECT
    'Наружная' AS side,
    ext_finish_group AS finish_group,
    COUNT(*) AS items_count,
    ROUND(SUM(COALESCE(amount_rub, 0)), 2) AS total_revenue,
    ROUND(AVG(CASE WHEN amount_rub > 0 THEN amount_rub END), 2) AS avg_price
FROM raw_rows
WHERE row_type = 'order_item' AND is_exact_duplicate = 0
GROUP BY ext_finish_group
UNION ALL
SELECT
    'Внутренняя' AS side,
    int_finish_group AS finish_group,
    COUNT(*) AS items_count,
    ROUND(SUM(COALESCE(amount_rub, 0)), 2) AS total_revenue,
    ROUND(AVG(CASE WHEN amount_rub > 0 THEN amount_rub END), 2) AS avg_price
FROM raw_rows
WHERE row_type = 'order_item' AND is_exact_duplicate = 0
GROUP BY int_finish_group
ORDER BY side, items_count DESC;

-- 11. Продуктовая аналитика: бренды замков и доля доводчиков
CREATE VIEW v_product_locks AS
SELECT
    lock_brand,
    COUNT(*) AS items_count,
    SUM(has_closer) AS with_closer_cnt,
    ROUND(100.0 * SUM(has_closer) / NULLIF(COUNT(*), 0), 1) AS closer_share_pct,
    ROUND(SUM(COALESCE(amount_rub, 0)), 2) AS total_revenue,
    ROUND(AVG(CASE WHEN amount_rub > 0 THEN amount_rub END), 2) AS avg_price
FROM raw_rows
WHERE row_type = 'order_item' AND is_exact_duplicate = 0
GROUP BY lock_brand
ORDER BY items_count DESC;

-- 12. География: районы Череповца и самовывоз
CREATE VIEW v_geography_districts AS
WITH total AS (
    SELECT COUNT(*) AS all_cnt
    FROM raw_rows
    WHERE row_type = 'order_item' AND is_exact_duplicate = 0
)
SELECT
    district,
    delivery_mode,
    COUNT(*) AS items_count,
    ROUND(100.0 * COUNT(*) / NULLIF((SELECT all_cnt FROM total), 0), 1) AS share_pct,
    ROUND(SUM(COALESCE(amount_rub, 0)), 2) AS total_revenue,
    ROUND(AVG(CASE WHEN amount_rub > 0 THEN amount_rub END), 2) AS avg_price
FROM raw_rows
WHERE row_type = 'order_item' AND is_exact_duplicate = 0
GROUP BY district, delivery_mode
ORDER BY items_count DESC;

-- 13. География: топ улиц Череповца (только адреса с установкой/доставкой)
CREATE VIEW v_geography_streets AS
SELECT
    street_norm AS street,
    district,
    COUNT(*) AS items_count,
    COUNT(DISTINCT client_key) AS unique_clients,
    ROUND(SUM(COALESCE(amount_rub, 0)), 2) AS total_revenue,
    ROUND(AVG(CASE WHEN amount_rub > 0 THEN amount_rub END), 2) AS avg_price
FROM raw_rows
WHERE row_type = 'order_item'
  AND is_exact_duplicate = 0
  AND delivery_mode = 'Установка / доставка'
  AND street_norm NOT IN ('Не указано', 'Прочие адреса')
GROUP BY street_norm, district
ORDER BY items_count DESC;

-- 14. Каналы оплаты и юрлица (НАЛ / Напрямую в кассу / Безнал · ИП vs ООО · Gross vs справочный Net после налога)
CREATE VIEW v_entity_channel_kpi AS
WITH grouped AS (
    SELECT
        o.source_year AS year,
        o.payment_channel,
        o.legal_entity,
        GROUP_CONCAT(DISTINCT o.legal_entity_name) AS entity_names,
        o.client_type,
        COUNT(*) AS orders_count,
        SUM(o.items_count) AS items_count,
        SUM(COALESCE(o.units_count, o.items_count)) AS units_count,
        COUNT(DISTINCT o.client_id) AS unique_clients,
        ROUND(SUM(COALESCE(o.total_amount, 0)), 2) AS gross_revenue,
        ROUND(SUM(COALESCE(o.total_amount, 0)) / NULLIF(COUNT(*), 0), 2) AS avg_order_check,
        ROUND(SUM(COALESCE(o.total_prepay, 0)), 2) AS total_prepay
    FROM orders o
    GROUP BY o.source_year, o.payment_channel, o.legal_entity, o.client_type
)
SELECT
    g.year,
    g.payment_channel,
    CASE g.payment_channel
        WHEN 'cash' THEN 'НАЛ (розница / договоры)'
        WHEN 'cash_direct_cashbox' THEN 'НАЛ — напрямую в кассу (Сашин заказ)'
        WHEN 'cashless' THEN 'БЕЗНАЛ (счета)'
        ELSE 'Архив (общий файл 2015–2023)'
    END AS channel_label,
    g.legal_entity,
    g.entity_names,
    g.client_type,
    g.orders_count,
    g.items_count,
    g.units_count,
    g.unique_clients,
    g.gross_revenue,
    g.avg_order_check,
    g.total_prepay,
    COALESCE(tc.est_tax_rate_pct, 0.0) AS est_tax_rate_pct,
    ROUND(g.gross_revenue * COALESCE(tc.est_tax_rate_pct, 0.0) / 100.0, 2) AS est_tax_rub,
    ROUND(g.gross_revenue * (1.0 - COALESCE(tc.est_tax_rate_pct, 0.0) / 100.0), 2) AS est_net_after_tax,
    tc.threshold_rub AS usn_threshold_rub,
    CASE
        WHEN tc.threshold_rub IS NOT NULL AND tc.threshold_rub > 0
        THEN ROUND(100.0 * g.gross_revenue / tc.threshold_rub, 1)
        ELSE NULL
    END AS usn_threshold_pct
FROM grouped g
LEFT JOIN tax_config tc ON tc.legal_entity = g.legal_entity
ORDER BY g.year DESC, g.gross_revenue DESC;

-- 15. Условия и статусы оплаты (в долг / рассрочка / взаимозачёт / предоплата; история отделена от открытой дебиторки)
CREATE VIEW v_payment_terms_summary AS
WITH year_totals AS (
    SELECT source_year AS year, SUM(COALESCE(total_amount, 0)) AS year_revenue
    FROM orders
    GROUP BY source_year
)
SELECT
    o.source_year AS year,
    o.payment_channel,
    o.payment_terms,
    CASE o.payment_terms
        WHEN 'prepaid_full' THEN '100% предоплата'
        WHEN 'prepaid_partial' THEN 'Частичная предоплата'
        WHEN 'postpay_debt' THEN 'В долг / постоплата'
        WHEN 'installment' THEN 'Рассрочка'
        WHEN 'barter' THEN 'Взаимозачёт (бартер)'
        ELSE 'Не указано'
    END AS terms_label,
    o.payment_status,
    CASE o.payment_status
        WHEN 'historical_closed' THEN 'Архив (погашено)'
        WHEN 'paid_after_debt' THEN 'Погашен (был в долг)'
        WHEN 'paid' THEN 'Оплачено'
        WHEN 'partial' THEN 'Частично оплачено'
        WHEN 'open_debt' THEN 'Открытый долг (!)'
        ELSE 'Ожидает оплаты'
    END AS status_label,
    COUNT(*) AS orders_count,
    SUM(o.items_count) AS items_count,
    ROUND(SUM(COALESCE(o.total_amount, 0)), 2) AS total_revenue,
    ROUND(SUM(COALESCE(o.total_prepay, 0)), 2) AS total_prepay,
    ROUND(100.0 * SUM(COALESCE(o.total_amount, 0)) / NULLIF(yt.year_revenue, 0), 1) AS share_of_year_revenue_pct
FROM orders o
JOIN year_totals yt ON yt.year = o.source_year
GROUP BY o.source_year, o.payment_channel, o.payment_terms, o.payment_status
ORDER BY o.source_year DESC, total_revenue DESC;

-- 16. Реестр зарезервированных и пропущенных номеров договоров (0% ПДн; объединяет Excel-реестр и Adjustment Layer CRM)
CREATE VIEW v_reserved_contracts AS
SELECT
    rc.reserve_id,
    rc.source_year AS year,
    rc.payment_channel,
    rc.contract_num,
    rc.source_file,
    rc.excel_row,
    COALESCE(ov.order_date, rc.order_date) AS order_date,
    rc.reserve_reason,
    CASE rc.reserve_reason
        WHEN 'reserved_blank' THEN 'Пустая строка-резерв'
        WHEN 'needs_amount' THEN 'Сумма затёрта формулой =SUM'
        WHEN 'missing_gap' THEN 'Пропуск в нумерации'
        ELSE rc.reserve_reason
    END AS reason_label,
    COALESCE(ov.status, rc.reserve_reason) AS effective_status,
    CASE COALESCE(ov.status, rc.reserve_reason)
        WHEN 'filled' THEN 'Заполнено вручную (в выручке)'
        WHEN 'voided' THEN 'Бланк аннулирован'
        WHEN 'reserved_blank' THEN 'Ожидает ручного ввода'
        WHEN 'needs_amount' THEN 'Нужно внести сумму'
        WHEN 'missing_gap' THEN 'Пропуск — проверить бланк'
        ELSE COALESCE(ov.status, rc.reserve_reason)
    END AS status_label,
    CASE WHEN ov.override_id IS NOT NULL THEN 1 ELSE 0 END AS is_manual_override,
    COALESCE(ov.amount_rub, 0) AS override_amount,
    COALESCE(ov.prepay_rub, 0) AS override_prepay,
    COALESCE(ov.legal_entity, 'ИП') AS legal_entity,
    COALESCE(ov.payment_terms, 'unknown') AS payment_terms,
    COALESCE(NULLIF(ov.adjustment_reason, ''), rc.note) AS note,
    COALESCE(ov.updated_by, '') AS updated_by,
    COALESCE(ov.updated_at, '') AS updated_at,
    COALESCE(ov.linked_order_key, '') AS linked_order_key
FROM reserved_contracts rc
LEFT JOIN crm_reserved_overrides ov
  ON ov.source_year = rc.source_year
 AND ov.payment_channel = rc.payment_channel
 AND ov.contract_num = rc.contract_num
ORDER BY rc.source_year DESC, CAST(rc.contract_num AS INTEGER), rc.contract_num;
