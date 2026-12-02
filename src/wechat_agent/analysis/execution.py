"""Durable per-operation request quotas, separate from per-unit retry limits."""
from dataclasses import dataclass
import time

from ..model.contracts import ModelCallError


# Failed attempts that can be re-run against the same archive and authorization.
RESUMABLE_FAILURES = frozenset({
    'model_timeout', 'model_connect_timeout', 'model_temporary_error',
    'rate_limited', 'model_retry_limit', 'model_retry_cooling_down', 'retry_after_exceeds_deadline',
    'output_truncated', 'model_reasoning_output_exhausted', 'agent_result_unknown', 'agent_retry_blocked', 'output_invalid', 'completion_not_finished', 'chunk_source_outside_unit',
    'unit_request_limit', 'call_request_limit',
})


class ExecutionBudgetExhausted(ModelCallError):
    def __init__(self, counter: str, limit: int):
        super().__init__('analysis_budget_paused')
        self.counter = counter
        self.limit = limit


@dataclass(frozen=True)
class ExecutionBudget:
    max_calls: int = 20
    max_elapsed_seconds: int = 600

    def reserve(self, conn, account_id: str, operation_id: str) -> None:
        # Called in the same transaction as model attempt reservation.
        now = time.time()
        conn.execute(
            'INSERT INTO analysis_execution(account_id,operation_id,started_at) VALUES(?,?,?) ON CONFLICT DO NOTHING',
            (account_id, operation_id, now),
        )
        updated = conn.execute(
            '''UPDATE analysis_execution SET requests=requests+1
               WHERE account_id=? AND operation_id=? AND requests<? AND started_at>?''',
            (account_id, operation_id, self.max_calls, now-self.max_elapsed_seconds),
        )
        if not updated.rowcount:
            requests = conn.execute('SELECT requests FROM analysis_execution WHERE account_id=? AND operation_id=?',
                                    (account_id, operation_id)).fetchone()[0]
            if requests >= self.max_calls:
                raise ExecutionBudgetExhausted('analysis_request_limit', self.max_calls)
            raise ExecutionBudgetExhausted('analysis_time_limit_seconds', self.max_elapsed_seconds)
