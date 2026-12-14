variable "region" {
  description = "AWS region. Keep it the same as bootstrap and app."
  type        = string
  default     = "ap-southeast-2"
}

variable "alert_email" {
  description = "Where budget alerts go. Set it in terraform.tfvars (gitignored), not here."
  type        = string

  validation {
    condition     = can(regex("^[^@ ]+@[^@ ]+[.][^@ ]+$", var.alert_email))
    error_message = "alert_email must be an email address."
  }
}

variable "monthly_budget_usd" {
  description = "Monthly AWS spend that counts as 100%. Alerts at 50, 80 and 100% of actual spend, and when the forecast passes 100%."
  type        = number
  default     = 20

  validation {
    condition     = var.monthly_budget_usd > 0
    error_message = "monthly_budget_usd must be more than 0."
  }
}

variable "ecr_repositories" {
  description = "Container image repositories. backend is one image for both the api and the worker (D-015)."
  type        = set(string)
  default     = ["support-agent/backend", "support-agent/store-api", "support-agent/web"]
}

variable "images_to_keep" {
  description = "How many images each repository keeps; older ones are deleted."
  type        = number
  default     = 10
}

variable "github_repository" {
  description = <<-EOT
    The GitHub repository whose workflows may use the AWS roles (Step 9.4), as GitHub
    writes it in the OIDC subject: OWNER@OWNER_ID/REPO@REPO_ID. The numeric ids stay with
    the account and the repository, so a repository later created under the same name
    doesn't match. CloudTrail's AssumeRoleWithWebIdentity events show the exact text.
  EOT
  type        = string
  default     = "AA7696@98119263/support-agent@1483889790"

  validation {
    condition     = can(regex("^[^@/]+@[0-9]+/[^@/]+@[0-9]+$", var.github_repository))
    error_message = "github_repository must look like OWNER@OWNER_ID/REPO@REPO_ID."
  }
}
