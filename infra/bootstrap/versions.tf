terraform {
  # 1.10 brought S3's own lock file (use_lockfile), which foundation and app rely on.
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0" # any 6.x; .terraform.lock.hcl records the exact one
    }
  }

  # No backend block: this stack keeps its state on this machine (terraform.tfstate,
  # gitignored). It creates the bucket every other stack keeps its state in, so it can't
  # keep its own state there. It holds one bucket and rarely changes; if the file is lost,
  # `terraform import` takes the bucket back.
}

provider "aws" {
  region = var.region

  # Every resource gets these tags, so the bill and the console show what belongs to
  # the project.
  default_tags {
    tags = {
      Project   = "support-agent"
      ManagedBy = "terraform"
      Stack     = "bootstrap"
    }
  }
}
