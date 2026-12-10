-- Schema 34: Merge legacy '无效' stage into silent '暂缓' and clear unconfirmed suggested todos on paused merchants.

UPDATE merchant_cards
SET stage = '暂缓',
    stage_locked = 1
WHERE stage = '无效';

DELETE FROM merchant_todos
WHERE status = 'suggested'
  AND EXISTS (
      SELECT 1
      FROM merchant_cards mc
      WHERE mc.account_id = merchant_todos.account_id
        AND mc.contact_id = merchant_todos.contact_id
        AND mc.stage = '暂缓'
  );
