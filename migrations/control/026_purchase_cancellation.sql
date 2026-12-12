-- An occurrence keeps its ticket after completion; unrelated goals on the
-- same purchase order still follow ordinary active-thread merging.
ALTER TABLE control_tickets ADD COLUMN cancellation_key text;
CREATE UNIQUE INDEX control_tickets_cancellation_key
    ON control_tickets (tenant_id, cancellation_key) WHERE cancellation_key IS NOT NULL;

-- An old source receipt still describes the current cancellation only when
-- its ERP company/order and its saved current observation can be verified.
-- Legacy manual plans carry that identity in Odoo and are adopted on lookup.
WITH observed AS (
    SELECT tenant_id, ticket_id, payload->>'external_event_id' AS event_id,
           payload->'input'->'facts' AS facts
    FROM control_effects WHERE payload->>'source_id' = 'odoo20.purchase_order'
    UNION ALL
    SELECT tenant_id, ticket_id, body->>'external_event_id', body->'facts'->'facts'
    FROM control_inputs WHERE body->>'source_id' = 'odoo20.purchase_order'
    UNION ALL
    SELECT p.tenant_id, a.ticket_id, p.external_event_id, p.payload->'facts'
    FROM control_source_pending_events p
    JOIN control_triggers t ON (p.tenant_id,p.source_id,p.external_event_id)
                             = (t.tenant_id,t.source_id,t.external_event_id)
                           AND p.payload->>'payload_hash' = t.payload_hash
    JOIN control_trigger_admissions a ON a.trigger_id = t.id
    WHERE p.source_id = 'odoo20.purchase_order'
), matching AS (
    SELECT o.tenant_id, o.ticket_id,
           coalesce(o.facts #>> '{purchase_order,company_id,0}',
                    o.facts #>> '{purchase_order,company_id}') AS company,
           o.facts #>> '{purchase_order,id}' AS purchase
    FROM observed o
    JOIN control_source_state s ON s.tenant_id = o.tenant_id
        AND s.source_id = 'odoo20.purchase_order:' || (o.facts #>> '{purchase_order,id}')
        AND s.state->'current' = o.facts->'current'
    WHERE o.event_id LIKE 'purchase:%:supply_cancelled:%'
      AND o.facts #>> '{current,state}' = 'cancel'
), unambiguous AS (
    SELECT tenant_id, company || ':' || purchase || ':1' AS key,
           min(ticket_id::text)::uuid AS ticket_id
    FROM matching WHERE company ~ '^[1-9][0-9]*$' AND purchase ~ '^[1-9][0-9]*$'
    GROUP BY tenant_id, company, purchase HAVING count(DISTINCT ticket_id) = 1
)
UPDATE control_tickets t SET cancellation_key = u.key
FROM unambiguous u WHERE t.id = u.ticket_id AND t.tenant_id = u.tenant_id
  AND (SELECT count(*) FROM unambiguous other WHERE other.ticket_id = u.ticket_id) = 1;
