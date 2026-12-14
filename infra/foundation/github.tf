# GitHub Actions into AWS without stored keys (Step 9.4, D-052).
#
# Each workflow run gets a token signed by GitHub that names the repository and the GitHub
# environment the job runs in. AWS checks the signature against GitHub's OIDC provider
# and the role's trust policy, then hands out credentials that expire within the hour.
#
# Two roles, one per GitHub environment (each limited to master in the repository's
# settings):
#   deploy  every push to master: push images, run migrations, roll the services over.
#           It can't create or delete infrastructure.
#   infra   the "Environment up" and "Environment down" buttons: terraform apply and
#           destroy of infra/app, so it needs to manage nearly everything.

data "aws_caller_identity" "current" {}

locals {
  account = data.aws_caller_identity.current.account_id
  github  = "token.actions.githubusercontent.com"
}

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://${local.github}"
  client_id_list = ["sts.amazonaws.com"] # the audience aws-actions/configure-aws-credentials asks for
  # No thumbprint: AWS checks GitHub's certificate against its own trusted CAs.
}

# Who may take a role: a job of this repository running in the given GitHub environment.
data "aws_iam_policy_document" "github_trust" {
  for_each = toset(["deploy", "infra"])

  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.github}:aud"
      values   = ["sts.amazonaws.com"]
    }
    # A job with `environment: deploy` gets the subject
    #   repo:OWNER@OWNER_ID/REPO@REPO_ID:environment:deploy
    # (the ids were added by GitHub; the first run, with names only, was refused). Forks,
    # other branches (blocked by the environment's branch rule) and other repositories
    # never get this exact subject.
    condition {
      test     = "StringEquals"
      variable = "${local.github}:sub"
      values   = ["repo:${var.github_repository}:environment:${each.key}"]
    }
  }
}

# --- deploy: the role every push to master uses ------------------------------------------

resource "aws_iam_role" "github_deploy" {
  name                 = "support-agent-github-deploy"
  description          = "GitHub Actions, environment deploy: push images and roll out ECS services"
  assume_role_policy   = data.aws_iam_policy_document.github_trust["deploy"].json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "deploy" {
  statement {
    sid       = "EcrLogin"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"] # this action has no resource to name
  }
  statement {
    sid = "EcrPushOurImages"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:CompleteLayerUpload",
      "ecr:DescribeImages",
      "ecr:InitiateLayerUpload",
      "ecr:PutImage",
      "ecr:UploadLayerPart",
    ]
    resources = [for repo in aws_ecr_repository.this : repo.arn]
  }
  statement {
    sid       = "ReadAndCopyTaskDefinitions"
    actions   = ["ecs:DescribeTaskDefinition", "ecs:RegisterTaskDefinition"]
    resources = ["*"] # these actions can't be limited to a resource
  }
  statement {
    sid     = "SeeTheCluster"
    actions = ["ecs:DescribeClusters"]
    resources = [
      "arn:aws:ecs:${var.region}:${local.account}:cluster/support-agent",
    ]
  }
  statement {
    sid       = "RollOutOurServices"
    actions   = ["ecs:DescribeServices", "ecs:UpdateService"]
    resources = ["arn:aws:ecs:${var.region}:${local.account}:service/support-agent/*"]
  }
  statement {
    sid       = "RunOneOffTasks"
    actions   = ["ecs:RunTask"]
    resources = ["arn:aws:ecs:${var.region}:${local.account}:task-definition/support-agent-*"]
    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = ["arn:aws:ecs:${var.region}:${local.account}:cluster/support-agent"]
    }
  }
  statement {
    sid       = "WatchOneOffTasks"
    actions   = ["ecs:DescribeTasks"]
    resources = ["arn:aws:ecs:${var.region}:${local.account}:task/support-agent/*"]
  }
  statement {
    sid       = "ReadTaskLogs"
    actions   = ["logs:GetLogEvents"]
    resources = ["arn:aws:logs:${var.region}:${local.account}:log-group:/support-agent/*:log-stream:*"]
  }
  # A task definition names an execution role and a task role; registering or running it
  # means handing those roles to ECS. Only the app's own roles (infra/app/ecs.tf), and only
  # to ECS tasks. Not support-agent-* : that would include the GitHub roles themselves.
  statement {
    sid     = "HandTheAppRolesToEcs"
    actions = ["iam:PassRole"]
    resources = [
      "arn:aws:iam::${local.account}:role/support-agent-ecs-execution",
      "arn:aws:iam::${local.account}:role/support-agent-*-task",
    ]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "github_deploy" {
  name   = "deploy"
  role   = aws_iam_role.github_deploy.id
  policy = data.aws_iam_policy_document.deploy.json
}

# --- infra: the role the up and down buttons use ------------------------------------------

resource "aws_iam_role" "github_infra" {
  name                 = "support-agent-github-infra"
  description          = "GitHub Actions, environment infra: terraform apply and destroy of infra/app"
  assume_role_policy   = data.aws_iam_policy_document.github_trust["infra"].json
  max_session_duration = 7200 # apply, setup and checks can take more than an hour
}

# infra/app creates networks, databases, IAM roles, a load balancer and CloudFront; a list
# of exact permissions would be long and break with each new resource. The protection is
# who may take the role: only a job in the infra environment, which only master can use,
# started by hand from the Actions tab.
resource "aws_iam_role_policy_attachment" "github_infra" {
  role       = aws_iam_role.github_infra.name
  policy_arn = "arn:aws:iam::aws:policy/AdministratorAccess"
}
