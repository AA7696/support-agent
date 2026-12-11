# Cost alarms first (Step 9.1, D-014): before anything that bills by the hour exists, an
# email says when spending heads past the limit. Budgets that only notify are free.
#
# AWS sends a confirmation email to the address the first time; alerts arrive only after
# it's confirmed. Billing data lags by up to a day, so an alert is a warning, not a brake:
# it doesn't stop anything. `terraform destroy` on the app stack is the brake.

locals {
  # [threshold %, ACTUAL or FORECASTED]
  budget_alerts = [
    [50, "ACTUAL"],
    [80, "ACTUAL"],
    [100, "ACTUAL"],
    [100, "FORECASTED"], # on track to pass the limit by the end of the month
  ]
}

resource "aws_budgets_budget" "monthly" {
  name         = "support-agent-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  dynamic "notification" {
    for_each = local.budget_alerts
    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value[0]
      threshold_type             = "PERCENTAGE"
      notification_type          = notification.value[1]
      subscriber_email_addresses = [var.alert_email]
    }
  }
}
