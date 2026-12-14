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

## Container images (Step 9.3a)

Each app folder has a Dockerfile (D-050): `backend` (the api and the worker), `store_api`
and `web`.

**Try them locally** against the Docker Compose services. The dev servers can keep
running, because the containers use other ports:

```
docker compose -f docker-compose.yml -f docker-compose.apps.yml up -d --build --wait
# store page: http://127.0.0.1:13000/store · api: http://127.0.0.1:18002/health/ready
docker compose -f docker-compose.yml -f docker-compose.apps.yml rm -sf store-api api worker web
```

**Push them to ECR,** tagged with the current commit. Commit first; the script refuses
otherwise:

```
export AWS_PROFILE=support-agent
infra/push-images.sh
aws ecr describe-images --repository-name support-agent/backend --query "imageDetails[].[imageTags[0],imageSizeInBytes]"
```

## The app stack (Step 9.2 on): created and destroyed on demand

It holds the network, Postgres (RDS), Valkey (ElastiCache), the SQS queues and the secrets
in SSM. **It costs about $0.048 an hour while it exists** (Sydney prices, checked
2026-12-12):

| Resource | Price |
|---|---|
| RDS `db.t4g.micro` | $0.025 an hour |
| 20 GB gp3 storage | $0.004 an hour |
| Valkey `cache.t4g.micro` | $0.0192 an hour |
| VPC, SQS, SSM Standard | free or within the free tier |

Step 9.3 adds the load balancer and containers. Destroy the stack when you're done.

```
export AWS_PROFILE=support-agent
cd infra/app

# Once: which Valkey versions Sydney offers. Set valkey_version if 8.1 isn't listed.
aws elasticache describe-cache-engine-versions --engine valkey --query "CacheEngineVersions[].EngineVersion"

terraform init -backend-config="bucket=$(terraform -chdir=../bootstrap output -raw state_bucket)"
terraform plan        # Plan: 39 to add
terraform apply       # RDS takes about 5-10 minutes, Valkey about 10
terraform plan        # must say: No changes.
```

**Git Bash on Windows** rewrites arguments that start with `/` into Windows paths, so prefix the SSM commands below with `MSYS_NO_PATHCONV=1`, as shown. PowerShell and Linux don't need it.

**The OpenAI key** never goes through Terraform. Terraform makes the parameter with the
placeholder `set-me` and never changes it again. After each fresh apply, set the real key
yourself. It isn't echoed and stays out of your shell history:

```
read -rs OPENAI_KEY        # paste the key, press Enter
MSYS_NO_PATHCONV=1 aws ssm put-parameter --name /support-agent/OPENAI_API_KEY --type SecureString --overwrite --value "$OPENAI_KEY"
unset OPENAI_KEY
```

**Checks:**

1. The database isn't public. This should print `False`:
   ```
   aws rds describe-db-instances --db-instance-identifier support-agent --query "DBInstances[0].PubliclyAccessible"
   ```
2. The secret names exist. This lists names only, never values:
   ```
   MSYS_NO_PATHCONV=1 aws ssm get-parameters-by-path --path /support-agent/ --query "Parameters[].Name"
   ```
3. The queue round trip:
   ```
   Q=$(terraform output -raw sqs_queue_url)
   aws sqs send-message --queue-url "$Q" --message-body hello
   aws sqs receive-message --queue-url "$Q"
   ```
   The message comes back. Don't delete it. Receive it twice more, 5 minutes apart,
   because the visibility timeout is 300 s. After the third receive it moves to the
   dead-letter queue: check with `aws sqs receive-message --queue-url "$(terraform output -raw sqs_dlq_url)"`.
4. **From inside the VPC.** Your laptop can't reach the database or Valkey; that's by design.
   1. In the AWS console, open **CloudShell → Actions → Create VPC environment**.
   2. Choose the VPC, one **private** subnet, and the security group from
      `terraform output app_security_group_id`.
   3. In that shell, run the two commands below with the endpoints from
      `terraform output db_endpoint` and `terraform output redis_endpoint`.

   ```
   openssl s_client -starttls postgres -connect <db_endpoint>:5432 -brief </dev/null
   # expect: CONNECTION ESTABLISHED ... Protocol version: TLSv1.3
   printf 'PING\r\n' | openssl s_client -connect <redis_endpoint>:6379 -quiet 2>/dev/null
   # expect: -NOAUTH Authentication required. (reachable over TLS, and the password is enforced)
   ```
   The VPC environment has no internet and no route to AWS APIs, so it can't install `psql`
   or read SSM. The migrations and pgvector are tested in 9.3, from a container.

**Destroy** when finished. This takes about 10 minutes, and the bill stops:

```
terraform destroy
```

Destroying deletes the data, because no final snapshot is taken (D-049). The next apply
makes new passwords and a new database; set the OpenAI key again.

## Running the whole system on AWS (Step 9.3b)

The app stack also runs the four apps on ECS Fargate:
- `web` sits behind the load balancer, and CloudFront serves it over HTTPS.
- `api` and `store-api` are internal only.
- The worker scales on the queue.

**It costs about $0.17 an hour while it exists** (D-051). Destroy it after each session.

**Once, on your laptop:** install AWS's Session Manager plugin for Windows
(`SessionManagerPluginSetup.exe` from AWS's "Install the Session Manager plugin for the AWS
CLI" page), then open a new terminal; `session-manager-plugin` should say it's installed.
ECS Exec needs it.

**Each session:**

```
export AWS_PROFILE=support-agent
cd infra/app
cp terraform.tfvars.example terraform.tfvars   # once; set image_tag to the tag you pushed
terraform apply                                # about 90 resources; CloudFront takes 5-10 minutes
```

Then, in order:

1. **The OpenAI key** (the "OpenAI key" commands above), then restart the two apps that
   read it:
   ```
   aws ecs update-service --cluster support-agent --service api --force-new-deployment --query service.serviceName
   aws ecs update-service --cluster support-agent --service worker --force-new-deployment --query service.serviceName
   ```
2. **The databases,** as one-off tasks that show their output:
   ```
   bash ../run-task.sh api alembic upgrade head     # tables, pgvector, the demo-store tenant
   bash ../run-task.sh store-api store-reset        # the store's database and its seed data
   ```
3. **Your staff login,** from a shell inside the running api. Use **PowerShell** (not Git
   Bash: these lines are PowerShell syntax), which handles the interactive password prompt.
   Wait until `aws ecs describe-services --cluster support-agent --services api --query "services[0].deployments[].rolloutState"`
   shows a single `COMPLETED`. The password must be at least 12 characters:
   ```
   $env:AWS_PROFILE = "support-agent"
   $task = aws ecs list-tasks --cluster support-agent --service-name api --query "taskArns[0]" --output text
   aws ecs execute-command --cluster support-agent --task $task --container api --interactive --command "support-create-user --email me@demo-store.example.com --name Me --role admin"
   ```
4. **Open the site:** `terraform output site_url`.

**Checks:**

- **Customer chat:** the store page loads, the chat shows progress lines, then the reply.
  That proves SSE through CloudFront and the load balancer.
- **Staff:** log in, and the inbox updates live.
- **The load balancer refuses direct visits:**
  ```
  curl -m 10 http://$(terraform output -raw alb_dns_name)
  ```
  This should time out; only CloudFront's addresses are let in.
- **Nothing internal is public:** `api` and `store-api` have no load balancer and their
  security groups admit only our own tasks.
- **Logs:**
  ```
  MSYS_NO_PATHCONV=1 aws logs tail /support-agent/worker --follow
  ```

**Destroy** when finished: `terraform destroy`. It takes 10-15 minutes, because CloudFront
has to be disabled before it can be deleted.

## Releasing from GitHub (Step 9.4)

GitHub Actions does the releasing, with no AWS keys stored anywhere (D-052). Each run
gets credentials from an OIDC role that expire within the hour.

| Workflow | When | Role (GitHub environment) | What it does |
|---|---|---|---|
| CI, jobs **Images** and **Deploy** | every push to `master`, after the checks pass | `deploy` | pushes the images (tag = commit); if an environment is up, runs the migrations with the new image, rolls the services over, and fails if ECS rolls back |
| **Environment up** | button in the Actions tab | `infra` | `apply`, the OpenAI key and staff password into SSM, restart, migrations, store seed data (new environment only), staff login |
| **Environment down** | button; type `destroy` | `infra` | `destroy` |

**Once, to set it up:**

1. Create the OIDC provider and the two roles (on your laptop):
   ```
   cd infra/foundation
   terraform plan      # 1 provider, 2 roles, their policies
   terraform apply
   terraform output    # github_deploy_role_arn and github_infra_role_arn
   ```
2. On GitHub, under **Settings → Environments**, create two environments, `deploy` and `infra`.
   For each:
   - **Deployment branches and tags:** Selected branches → add `master`.
   - **Environment variable** `AWS_ROLE_ARN`: the matching output from step 1.
3. In `infra` also add the variable `STAFF_EMAIL` (for example `me@demo-store.example.com`)
   and the secret `STAFF_PASSWORD` (at least 12 characters).
4. Under **Settings → Secrets and variables → Actions**, add the repository secret
   `OPENAI_API_KEY`. The eval job and Environment up both use it.

**Releasing:** push to `master`. With no environment up, the Deploy job says so and stops,
and the images wait in ECR for the next Environment up.

**Migrations must only add** (a table, a column, an index). The old code keeps serving
while they run, and keeps serving if the new tasks are rolled back. To remove something,
first release code that no longer uses it, then remove it in a later release.

The deploy job registers task definition revisions that Terraform doesn't know about.
Terraform ignores which revision a service runs, so `plan` stays "No changes.". Its
`image_tag` only chooses the images that a freshly created environment starts with.

**"Not authorized to perform sts:AssumeRoleWithWebIdentity"** means AWS refused GitHub's
token. CloudTrail records the subject GitHub actually sent, so compare it with the
trust policy (`github_repository` in `foundation`). Events can take up to 15 minutes to appear:

```
aws cloudtrail lookup-events \
  --lookup-attributes AttributeKey=EventName,AttributeValue=AssumeRoleWithWebIdentity \
  --max-results 2 --query "Events[].CloudTrailEvent" --output text \
  | grep -o '"userName":"[^"]*"\|"errorCode":"[^"]*"'
```

GitHub writes the subject as `repo:OWNER@OWNER_ID/REPO@REPO_ID:environment:NAME`.

## Rules

- **Security group rule descriptions** may use only letters, digits, spaces and
  `._-:/()#,@[]+=&;{}!$*`. No apostrophes: `plan` doesn't check this, `apply` fails.

- **Who runs what:** anyone may run `fmt`, `validate` and `plan`. `apply` and `destroy` of
  `infra/app` run from the Environment up and down workflows, which only the owner can
  start. `bootstrap` and `foundation` are applied by the owner from the laptop: they hold
  the roles the workflows use, so a workflow must not be able to change them.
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
