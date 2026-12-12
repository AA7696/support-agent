variable "region" {
  description = "AWS region. Keep it the same as bootstrap and foundation (D-048)."
  type        = string
  default     = "ap-southeast-2"
}

variable "name" {
  description = "Prefix for every resource name."
  type        = string
  default     = "support-agent"
}

variable "vpc_cidr" {
  description = "The VPC's address range. Subnets are carved out of it (/24 each)."
  type        = string
  default     = "10.20.0.0/16"
}

variable "db_instance_class" {
  description = "RDS size. db.t4g.micro: 2 vCPU (burstable), 1 GiB, the cheapest."
  type        = string
  default     = "db.t4g.micro"
}

variable "db_engine_version" {
  description = "Postgres major version; matches local (D-020). RDS picks the newest minor."
  type        = string
  default     = "17"
}

variable "db_storage_gb" {
  description = "Database disk (gp3). 20 GB is the gp3 minimum."
  type        = number
  default     = 20
}

variable "redis_node_type" {
  description = "ElastiCache node size."
  type        = string
  default     = "cache.t4g.micro"
}

variable "valkey_version" {
  description = "Valkey engine version. Check what the region offers first: aws elasticache describe-cache-engine-versions --engine valkey"
  type        = string
  default     = "8.1"
}
