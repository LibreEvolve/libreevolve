-- EVOLVE-BLOCK-START analytical_query
WITH order_totals AS (
    SELECT customer_id,
           COUNT(customer_id) AS order_count,
           SUM(amount) AS total_amount
    FROM orders
    GROUP BY customer_id
)
SELECT c.region, t.order_count, t.total_amount
FROM customers AS c
JOIN order_totals AS t ON t.customer_id = c.id
-- EVOLVE-BLOCK-END
