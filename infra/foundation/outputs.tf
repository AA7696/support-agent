output "ecr_repository_urls" {
  description = "Where `docker push` sends each image (Step 9.3, 9.4)."
  value       = { for name, repo in aws_ecr_repository.this : name => repo.repository_url }
}

output "budget_name" {
  value = aws_budgets_budget.monthly.name
}
