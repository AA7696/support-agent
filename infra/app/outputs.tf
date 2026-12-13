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

output "site_url" {
  description = "The site, over HTTPS (Step 9.3b)."
  value       = "https://${aws_cloudfront_distribution.main.domain_name}"
}

output "cluster_name" {
  value = aws_ecs_cluster.main.name
}

output "alb_dns_name" {
  description = "Should refuse direct visits: only CloudFront may reach it."
  value       = aws_lb.main.dns_name
}
