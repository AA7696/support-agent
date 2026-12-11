output "state_bucket" {
  description = "Give this to `terraform init -backend-config=\"bucket=...\"` in foundation and app."
  value       = aws_s3_bucket.state.id
}

output "region" {
  value = var.region
}
