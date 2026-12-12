output "vpc_id" {
  value = aws_vpc.main.id
}

output "public_subnet_ids" {
  value = aws_subnet.public[*].id
}

output "private_subnet_ids" {
  value = aws_subnet.private[*].id
}

output "app_security_group_id" {
  description = "Give this to the containers (9.3) and to a CloudShell VPC environment."
  value       = aws_security_group.app.id
}

output "db_endpoint" {
  value = aws_db_instance.main.address
}

output "redis_endpoint" {
  value = aws_elasticache_replication_group.main.primary_endpoint_address
}

output "sqs_queue_url" {
  value = aws_sqs_queue.agent_runs.url
}

output "sqs_dlq_url" {
  value = aws_sqs_queue.agent_runs_dlq.url
}

output "ssm_prefix" {
  description = "Where the secrets live: aws ssm get-parameters-by-path --path <this> (names only)."
  value       = "/${var.name}/"
}
