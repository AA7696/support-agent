# Infrastructure (Terraform)

The AWS setup as code (D-012). There are three stacks, each with its own state, so the cheap
permanent parts survive when the expensive app is destroyed (D-014, D-048):

| Stack | What it holds | State | Lifetime |
|---|---|---|---|
| `bootstrap/` | The S3 bucket every other stack keeps its state in | On this machine (`terraform.tfstate`, gitignored) | Permanent; made once |
| `foundation/` | Monthly budget with email alerts; ECR image repositories | S3, `foundation/terraform.tfstate` | Permanent; costs pennies |
| `app/` (Step 9.2 on) | Network, RDS, ElastiCache, SQS, Fargate, load balancer | S3, `app/terraform.tfstate` | Created and destroyed on demand |

The region is `ap-southeast-2` (Sydney) everywhere: the AWS account sits in an organization whose rules (an SCP) refuse other regions, us-east-1 and ap-south-1 included (D-048). Every resource is tagged `Project=support-agent`,
`ManagedBy=terraform`, and `Stack=<stack>`.

## Before the first run: an IAM identity, not root

Terraform must not use the account's root keys: anyone holding them controls the account.

1. Sign in to the AWS console as root once. Turn on MFA for root.
2. Create an admin identity:
   - IAM Identity Center (recommended): create a user with the `AdministratorAccess`
     permission set, then run `aws configure sso --profile support-agent`.
   - Or an IAM user with `AdministratorAccess`, MFA and an access key, then run
     `aws configure --profile support-agent`.
3. Check which identity you are using. The ARN must not end in `:root`:
   ```
   aws sts get-caller-identity --profile support-agent
   ```
4. If root has access keys, delete them under Security credentials.
5. Use the profile for every command here:
   - PowerShell: `$env:AWS_PROFILE = "support-agent"`
   - bash: `export AWS_PROFILE=support-agent`

## First-time setup

```
# 1. The state bucket (local state)
cd infra/bootstrap
terraform init
terraform plan                 # one bucket and its settings
terraform apply

# 2. Budgets and ECR (state in the bucket)
cd ../foundation
cp terraform.tfvars.example terraform.tfvars      # put your email in it
terraform init -backend-config="bucket=$(terraform -chdir=../bootstrap output -raw state_bucket)"
terraform plan                 # 1 budget, 3 repositories, 3 lifecycle policies
terraform apply
terraform plan                 # must say "No changes."
```

After the first apply, AWS emails the alert address with a confirmation link. Alerts
arrive only after you click it.

## Checking it worked

```
aws s3 ls s3://$(terraform -chdir=infra/bootstrap output -raw state_bucket)/foundation/
aws budgets describe-budgets --account-id $(aws sts get-caller-identity --query Account --output text)
aws ecr describe-repositories --query "repositories[].repositoryUri"
```

During an apply, a `foundation/terraform.tfstate.tflock` object appears next to the state
in the bucket and disappears afterwards. A second `plan` started at the same time waits
with "Error acquiring the state lock".

## Rules

- **Who runs what:** anyone may run `fmt`, `validate` and `plan`. Only the owner runs
  `apply` and `destroy`. Step 9.4 moves these to CI, using OIDC rather than stored keys.
- **Never commit** `*.tfstate`, `.terraform/` or `terraform.tfvars`; `.gitignore` excludes them.
  Do commit `.terraform.lock.hcl`: it pins the exact provider build, with hashes for
  Windows, Linux and Mac.
- **Upgrading the provider:**
  ```
  terraform init -upgrade
  terraform providers lock -platform=windows_amd64 -platform=linux_amd64 -platform=darwin_arm64 -platform=darwin_amd64
  ```
  Then commit the lock file.
- **The bucket can't be destroyed by Terraform** (`prevent_destroy`). That is deliberate.
- **Cost of this much:** about $0 a month.
  - Budgets that only notify are free.
  - An empty ECR repository is free; stored images cost $0.10 per GB-month.
  - The state files are a few KB in S3.
