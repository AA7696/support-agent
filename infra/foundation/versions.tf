terraform {
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0" # any 6.x; .terraform.lock.hcl records the exact one
    }
  }

  # State lives in the bucket bootstrap made. The bucket name holds the account id, so it
  # isn't written here; give it at init:
  #   terraform init -backend-config="bucket=$(terraform -chdir=../bootstrap output -raw state_bucket)"
  # use_lockfile: while a plan or apply runs, a .tflock file sits next to the state, and a
  # second run waits for it instead of corrupting the state (Terraform 1.10+, no DynamoDB).
  backend "s3" {
    key          = "foundation/terraform.tfstate"
    region       = "ap-southeast-2" # must match bootstrap's region
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project   = "support-agent"
      ManagedBy = "terraform"
      Stack     = "foundation"
    }
  }
}
