-- Schema 35: Isolate '备货中' (ordered) merchant pool from presales AI todos,
-- clear legacy split verify_intent suggested todos, and promote unconverted suggested todos to open.

DELETE FROM merchant_todos
WHERE status IN ('open', 'suggested')
  AND source = 'ai'
  AND EXISTS (
      SELECT 1
      FROM merchant_cards mc
      WHERE mc.account_id = merchant_todos.account_id
        AND mc.contact_id = merchant_todos.contact_id
        AND mc.stage IN ('备货中', '暂缓', '无效')
  );

DELETE FROM merchant_todos
WHERE status = 'suggested'
  AND COALESCE(dedupe_key, '') LIKE 'verify_intent:%';

DELETE FROM merchant_todos
WHERE status = 'suggested'
  AND source = 'ai'
  AND COALESCE(dedupe_key, '') LIKE 'ai|%'
  AND todo_id NOT IN (
      SELECT t1.todo_id
      FROM merchant_todos t1
      WHERE t1.status = 'suggested'
        AND t1.source = 'ai'
        AND COALESCE(t1.dedupe_key, '') LIKE 'ai|%'
        AND NOT EXISTS (
            SELECT 1
            FROM merchant_todos t2
            WHERE t2.account_id = t1.account_id
              AND t2.contact_id = t1.contact_id
              AND t2.status = 'suggested'
              AND t2.source = 'ai'
              AND COALESCE(t2.dedupe_key, '') LIKE 'ai|%'
              AND (
                  t2.created_at > t1.created_at
                  OR (t2.created_at = t1.created_at AND t2.todo_id > t1.todo_id)
              )
        )
  );

UPDATE merchant_todos
SET status = 'open'
WHERE status = 'suggested';
