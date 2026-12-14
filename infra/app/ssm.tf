# Secrets (Step 9.2, D-049): SecureString parameters under /support-agent/, named like the
# settings they fill. The containers (9.3) get them as environment variables at start;
# they never appear in code, images or task definitions.
#
# Generated here: they live in Terraform's state, which is encrypted and private (D-048).
# The OpenAI key is NOT: Terraform creates the parameter with a placeholder and never
# touches its value again; set it yourself (infra/README.md), so it never enters state.

resource "random_password" "jwt" {
  length  = 64
  special = false
}

resource "random_password" "customer_token" {
  length  = 64
  special = false
}

resource "random_password" "session" {
  length  = 64
  special = false
}

resource "random_password" "store_api_token" {
  length  = 48
  special = false
}

locals {
  db_tls  = "sslmode=verify-full&sslrootcert=/etc/ssl/rds-global-bundle.pem"
  db_base = "postgresql+psycopg://${aws_db_instance.main.username}:${random_password.db.result}@${aws_db_instance.main.address}:${aws_db_instance.main.port}"

  secrets = {
    # verify-full: encrypted, and the server must prove it's the real RDS (Amazon's CA
    # bundle is in the images, D-050).
    DATABASE_URL          = "${local.db_base}/support_agent?${local.db_tls}"
    STORE_DATABASE_URL    = "${local.db_base}/store?${local.db_tls}"
    REDIS_URL             = "rediss://:${random_password.redis.result}@${aws_elasticache_replication_group.main.primary_endpoint_address}:6379/0"
    JWT_SECRET            = random_password.jwt.result
    CUSTOMER_TOKEN_SECRET = random_password.customer_token.result
    STORE_API_TOKEN       = random_password.store_api_token.result
    SESSION_SECRET        = random_password.session.result # web's own login cookie (D-041)
  }
}

resource "aws_ssm_parameter" "secret" {
  for_each = local.secrets

  name  = "/${var.name}/${each.key}"
  type  = "SecureString" # encrypted with the AWS-managed key: free
  tier  = "Standard"
  value = each.value
}

resource "aws_ssm_parameter" "openai_api_key" {
  name  = "/${var.name}/OPENAI_API_KEY"
  type  = "SecureString"
  tier  = "Standard"
  value = "set-me" # replaced by hand; see infra/README.md

  lifecycle {
    ignore_changes = [value]
  }
}

# The first staff login's password (Step 9.4, D-052). Like the OpenAI key, Terraform only
# makes the parameter; the "Environment up" workflow fills it from a GitHub secret, and the
# one-off ops task reads it to create the user.
resource "aws_ssm_parameter" "staff_password" {
  name  = "/${var.name}/STAFF_PASSWORD"
  type  = "SecureString"
  tier  = "Standard"
  value = "set-me"

  lifecycle {
    ignore_changes = [value]
  }
}
