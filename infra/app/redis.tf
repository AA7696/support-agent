# Valkey, the open-source Redis (Step 9.2, D-037, D-049): live-update streams. One node,
# encrypted in transit (rediss://) and at rest, with a password on top of the security
# group.

resource "random_password" "redis" {
  length  = 48
  special = false # ElastiCache allows only some symbols, and it goes inside a URL
}

resource "aws_elasticache_subnet_group" "main" {
  name       = var.name
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_elasticache_replication_group" "main" {
  replication_group_id = var.name
  description          = "Live-update streams for support-agent"

  engine             = "valkey"
  engine_version     = var.valkey_version
  node_type          = var.redis_node_type
  num_cache_clusters = 1 # no replica: on-demand testing
  port               = 6379

  subnet_group_name  = aws_elasticache_subnet_group.main.name
  security_group_ids = [aws_security_group.redis.id]

  transit_encryption_enabled = true
  at_rest_encryption_enabled = true
  auth_token                 = random_password.redis.result

  automatic_failover_enabled = false
  snapshot_retention_limit   = 0
  apply_immediately          = true
}
