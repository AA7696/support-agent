# The S3 bucket that holds the Terraform state of every other stack (Step 9.1, D-048).
#
# Bucket names are global across all AWS accounts, so the account id goes in the name to
# make it unique and predictable: support-agent-tfstate-<account id>.

data "aws_caller_identity" "current" {}

resource "aws_s3_bucket" "state" {
  bucket = "support-agent-tfstate-${data.aws_caller_identity.current.account_id}"

  # Losing the state means Terraform forgets what it created. `terraform destroy` here
  # fails on purpose; delete the bucket by hand if you ever really mean it.
  lifecycle {
    prevent_destroy = true
  }
}

# Every write keeps the old version, so a broken or deleted state file can be restored.
resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration {
    status = "Enabled"
  }
}

# Old versions are kept for 90 days, then removed, so they don't pile up.
resource "aws_s3_bucket_lifecycle_configuration" "state" {
  bucket = aws_s3_bucket.state.id

  rule {
    id     = "expire-old-state-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 90
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  depends_on = [aws_s3_bucket_versioning.state]
}

# State can hold secrets (database passwords from Step 9.2 on). Encrypted at rest with
# S3's own keys: free, unlike a KMS key ($1 a month).
resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Never public, whatever a later policy or ACL says.
resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# Only the bucket's owner owns its objects; ACLs are switched off.
resource "aws_s3_bucket_ownership_controls" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# Refuse any request not made over HTTPS.
resource "aws_s3_bucket_policy" "state" {
  bucket = aws_s3_bucket.state.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.state.arn, "${aws_s3_bucket.state.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })

  depends_on = [aws_s3_bucket_public_access_block.state]
}
