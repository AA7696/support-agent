# Postgres (Step 9.2, D-007, D-049). One instance holds both databases, as locally:
# support_agent (created here) and store (created by `store-reset` on first run).
# pgvector ships with RDS; the backend's migration runs CREATE EXTENSION vector.

resource "random_password" "db" {
  length  = 32
  special = false # it goes inside a URL; 32 letters and digits are plenty
}

resource "aws_db_subnet_group" "main" {
  name       = var.name
  subnet_ids = aws_subnet.private[*].id # RDS requires subnets in two AZs
}

resource "aws_db_parameter_group" "main" {
  name   = "${var.name}-pg${var.db_engine_version}"
  family = "postgres${var.db_engine_version}"

  # Refuse unencrypted connections (the default in 17; written down so it stays).
  # A static parameter: AWS records it as pending-reboot, and anything else here shows
  # up as a change on every plan.
  parameter {
    name         = "rds.force_ssl"
    value        = "1"
    apply_method = "pending-reboot"
  }
}

resource "aws_db_instance" "main" {
  identifier     = var.name
  engine         = "postgres"
  engine_version = var.db_engine_version
  instance_class = var.db_instance_class

  allocated_storage = var.db_storage_gb
  storage_type      = "gp3"
  storage_encrypted = true

  db_name  = "support_agent"
  username = "support"
  password = random_password.db.result
  port     = 5432

  db_subnet_group_name   = aws_db_subnet_group.main.name
  parameter_group_name   = aws_db_parameter_group.main.name
  vpc_security_group_ids = [aws_security_group.db.id]
  publicly_accessible    = false
  multi_az               = false # a standby doubles the price; fine for on-demand testing

  backup_retention_period    = 1
  auto_minor_version_upgrade = true
  apply_immediately          = true

  # Test data only, so destroy takes no final snapshot (D-049 replaces D-014's snapshot
  # rule while building). Switch both back before keeping real data.
  skip_final_snapshot = true
  deletion_protection = false
}
