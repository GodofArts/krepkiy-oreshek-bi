-- SQL-витрины (Single Source of Truth) для базы «Крепкий Орешек» (2015–2023)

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

-- 1. Годовая аналитика (Grain: 1 строка = 1 год; включает флаг неполного года is_partial_year)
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
        ROUND(AVG(CASE WHEN lead_time_days BETWEEN 0 AND 180 THEN lead_time_days END), 1) AS avg_lead_days
    FROM orders
    GROUP BY source_year
)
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
    r.duplicate_revenue_excluded
FROM raw_stats r
LEFT JOIN order_stats o ON o.year = r.year
ORDER BY r.year;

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
