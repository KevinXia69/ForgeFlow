"""Evidence and authorization rules shown to Pi during a recovery investigation."""

INVESTIGATION_HELP = """Use the investigation tools to read bounded business evidence,
validate an evidence-backed draft, and prepare the validated request for review.
In every episode, query global policy using kind=policy and arguments={} for
anchor_date, margin and task_type; use its returned observation_id for those
fields. Separately query each order's policy for authorization and budget_cap.
Order-policy evidence cannot prove global policy, and deadlines or prices cannot
supply policy values. These facts are queryable; do not ask the user for them.
The fixed task authorization cannot be expanded or replaced. Add an order only
with evidence of its identity, existing authorization and explicit budget. Use
vendor_ref/offer_key for the canceled supply, never for a replacement; the solver
chooses replacements. Use
the structured feedback to investigate and revise; ask for clarification when
business authority or necessary facts are missing. Stop with a prepared plan,
a precise clarification, or a supported stop reason. Preparation does not execute
ERP changes and does not establish external benchmark success.
"""
