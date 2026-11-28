"""Apply recorded proposals from traces created before workflow-owned decisions."""
from datetime import timedelta

from .actions import Proposal
from .llm import BudgetReached, ModelError
from .policy import evaluate


async def recorded_proposal(model, before_call):
    for _ in range(2):
        before_call()
        response = await model.request("planner", content="{}")
        if response.failure:
            raise ModelError(f"Planner failed: {response.failure}")
        if len(response.calls) == 1:
            call, = response.calls
            return Proposal(call.name, call.arguments)
        if len(response.calls) > 1:
            raise ModelError("Planner returned multiple tools")
    raise ModelError("Planner did not call a tool after one reminder")


async def replay_legacy_proposals(self, order_id):
    denial = None
    remaining = self.limits.planner_calls_per_change

    def planner_call():
        nonlocal remaining
        if remaining == 0:
            raise ModelError("The planner reached its call limit for this change.")
        remaining -= 1

    while True:
        order = self.orders.get(order_id)
        try:
            proposal = await recorded_proposal(self.model, planner_call)
        except BudgetReached:
            raise
        except ModelError as error:
            self.audit("planner_failed", error=str(error))
            self._escalate(order_id, str(error))
            return
        verdict = evaluate(self.db, order, proposal, self.limits, now=self.clock.now,
                           calendar=self.calendar, hold=self.outbox.hold, legacy_replay=True)
        action = verdict.action
        reason = self.audit.safe_text(str(proposal.arguments.get("reason", "")).split("\n", 1)[0])
        arguments = {key: value for key, value in proposal.arguments.items() if key != "reason"}
        arguments = self.audit.safe_data(arguments)
        self.audit("planner_proposal", action=self.audit.safe_text(proposal.name), reason=reason,
                   arguments=arguments)
        denial = (dict(rule_id=verdict.deny, explanation=verdict.explanation)
                  if verdict.deny else None)
        self.audit("policy_verdict", allowed=denial is None, rule_ids=verdict.rules,
                   denial=verdict.deny, explanation=verdict.explanation)
        if denial:
            with self.db:
                count = self.db.execute("""
                    UPDATE work_orders SET denials = denials + 1 WHERE id=? RETURNING denials
                """, (order_id,)).fetchone()[0]
            if count >= 2:
                self._escalate(order_id, f"Policy denied two consecutive actions ({verdict.deny}).")
                return
            continue

        with self.db:
            self.db.execute("UPDATE work_orders SET denials=0 WHERE id=?", (order_id,))
        arguments = action.model_dump(mode="json", exclude={"reason", "work_order"})
        if proposal.name == "set_timer":
            self.orders.timer(order_id, action.timer_reason,
                              self.clock.now + timedelta(seconds=action.delay_seconds))
        elif proposal.name == "resolve_duplicate":
            self._resolve_duplicate(order_id, action)
        elif proposal.name == "escalate_to_owner":
            self._escalate(order_id, action.reason_code)
        else:
            self.outbox.queue(self.clock.now, order_id, proposal.name, arguments,
                              release_at=verdict.release_at)
        return
