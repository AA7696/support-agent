# Where the container images live (Step 9.1). Fargate pulls from here (Step 9.3); CI
# pushes here (Step 9.4). These stay when the app is destroyed: an empty repository is
# free, and stored images cost $0.10 per GB a month.

resource "aws_ecr_repository" "this" {
  for_each = var.ecr_repositories

  name = each.value

  # A tag (a git commit sha) always means the same image, so what runs is what was tested.
  image_tag_mutability = "IMMUTABLE"

  # Free basic scan for known vulnerabilities on every push.
  image_scanning_configuration {
    scan_on_push = true
  }

  # Encrypted with ECR's own keys (free). Refuses to delete a repository that still holds
  # images; empty it first.
  encryption_configuration {
    encryption_type = "AES256"
  }
  force_delete = false
}

resource "aws_ecr_lifecycle_policy" "this" {
  for_each = aws_ecr_repository.this

  repository = each.value.name
  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Delete untagged images (left over from failed pushes) after a day"
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = 1
        }
        action = { type = "expire" }
      },
      {
        rulePriority = 2
        description  = "Keep the newest ${var.images_to_keep} images"
        selection = {
          tagStatus   = "any"
          countType   = "imageCountMoreThan"
          countNumber = var.images_to_keep
        }
        action = { type = "expire" }
      },
    ]
  })
}
