"""Periodic sweep: guarantees the return sync even if a CRM event is lost."""

from collections import Counter
from datetime import date

from referral_sync.ports import Crm
from referral_sync.use_cases.sync_deal import Outcome, SyncDeal


class Reconcile:
    def __init__(
        self,
        crm: Crm,
        sync: SyncDeal,
        categories: frozenset[int],
        campaign_start: date,
    ) -> None:
        self._crm = crm
        self._sync = sync
        self._categories = categories
        self._start = campaign_start

    def run(self) -> Counter[Outcome]:
        """Deals of campaign leads (code on the lead) plus deals with the code filled in
        (typed on the deal), each once, through the same rule as the event.
        `campaign_start` only bounds the sweep; the campaign lock is the platform's."""
        ids: set[int] = set()
        for lead in self._crm.converted_leads_with_referral(self._start):
            for deal in self._crm.deals_of_lead(lead.id):
                ids.add(deal.id)
                # CRM conversion usually copies the student name; if it did not, fill it in.
                # Never overwrites what the sales team typed.
                if lead.student_names and not deal.student_names:
                    self._crm.write_student_names_on_deal(deal.id, lead.student_names)
        ids |= {d.id for d in self._crm.deals_with_referral(self._categories, self._start)}
        return Counter(self._sync.run(i) for i in sorted(ids))
