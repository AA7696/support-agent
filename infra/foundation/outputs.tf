output "ecr_repository_urls" {
  description = "Where `docker push` sends each image (Step 9.3, 9.4)."
  value       = { for name, repo in aws_ecr_repository.this : name => repo.repository_url }
}

output "budget_name" {
  value = aws_budgets_budget.monthly.name
}

# Step 9.4: put these in the GitHub environments as the variable AWS_ROLE_ARN.
output "github_deploy_role_arn" {
  description = "For the GitHub environment deploy."
  value       = aws_iam_role.github_deploy.arn
}

output "github_infra_role_arn" {
  description = "For the GitHub environment infra."
  value       = aws_iam_role.github_infra.arn
}
