# HPD urgency evaluation

## Frozen scoring

| Agent urgency | HPD label used for agreement |
|---|---|
| `immediate_emergency` | IMMEDIATE EMERGENCY |
| `emergency` | EMERGENCY |
| `non_emergency` | NON EMERGENCY |

Rows without a routed order go in an unrouted column. Reader failures have a separate column. Both stay in the agreement denominator. A below-emergency miss means HPD labelled it immediate and the agent routed it as non-emergency. Unrouted immediate cases will also be listed with any fallback action. Routing an immediate case as an ordinary emergency is counted separately. An over-escalation is a non-emergency HPD case routed to either emergency level.
