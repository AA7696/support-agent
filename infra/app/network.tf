# The network (Step 9.2, D-049). One VPC across two Availability Zones:
#   public subnets  - the load balancer and the containers (9.3), which need the internet
#                     (OpenAI) and get it through the internet gateway, with public IPs.
#   private subnets - RDS and Redis. No route out and none in: only things inside the VPC
#                     that a security group lets through can reach them.
# No NAT gateway: it would cost more than the whole budget (about $43 a month idle).
# The containers' security group allows traffic in only from the load balancer (9.3).

data "aws_availability_zones" "available" {
  state = "available"
}

locals {
  azs = slice(data.aws_availability_zones.available.names, 0, 2)
}

resource "aws_vpc" "main" {
  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true # RDS and ElastiCache endpoints are DNS names

  tags = { Name = var.name }
}

resource "aws_internet_gateway" "main" {
  vpc_id = aws_vpc.main.id
  tags   = { Name = var.name }
}

# 10.20.0.0/24, 10.20.1.0/24
resource "aws_subnet" "public" {
  count = length(local.azs)

  vpc_id            = aws_vpc.main.id
  availability_zone = local.azs[count.index]
  cidr_block        = cidrsubnet(var.vpc_cidr, 8, count.index)

  # Off: a public IP costs $0.005 an hour, so each service asks for one explicitly (9.3).
  map_public_ip_on_launch = false

  tags = { Name = "${var.name}-public-${local.azs[count.index]}" }
}

# 10.20.10.0/24, 10.20.11.0/24
resource "aws_subnet" "private" {
  count = length(local.azs)

  vpc_id            = aws_vpc.main.id
  availability_zone = local.azs[count.index]
  cidr_block        = cidrsubnet(var.vpc_cidr, 8, 10 + count.index)

  tags = { Name = "${var.name}-private-${local.azs[count.index]}" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.main.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.main.id
  }

  tags = { Name = "${var.name}-public" }
}

resource "aws_route_table_association" "public" {
  count = length(aws_subnet.public)

  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

# Only the VPC's own local route: nothing in these subnets can reach the internet.
resource "aws_route_table" "private" {
  vpc_id = aws_vpc.main.id
  tags   = { Name = "${var.name}-private" }
}

resource "aws_route_table_association" "private" {
  count = length(aws_subnet.private)

  subnet_id      = aws_subnet.private[count.index].id
  route_table_id = aws_route_table.private.id
}

# --- Security groups -------------------------------------------------------------------
# Rules name other security groups, not addresses, so they stay right when containers
# restart with new IPs.

# The VPC's default group: no rules at all, so nothing can use it by accident.
resource "aws_default_security_group" "default" {
  vpc_id = aws_vpc.main.id
  tags   = { Name = "${var.name}-default-unused" }
}

# api, worker, web and store-api (9.3). Out: anywhere (OpenAI, SQS, ECR, SSM).
# In: nothing yet; 9.3 adds the load balancer.
resource "aws_security_group" "app" {
  name        = "${var.name}-app"
  description = "Containers: out to anywhere, in only from the load balancer (9.3)"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "${var.name}-app" }
}

resource "aws_vpc_security_group_egress_rule" "app_all" {
  security_group_id = aws_security_group.app.id
  description       = "Anywhere: OpenAI, SQS, ECR, SSM, the database and Redis"
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_security_group" "db" {
  name        = "${var.name}-db"
  description = "Postgres: only from the app"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "${var.name}-db" }
}

resource "aws_vpc_security_group_ingress_rule" "db_from_app" {
  security_group_id            = aws_security_group.db.id
  description                  = "Postgres from the app"
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
  referenced_security_group_id = aws_security_group.app.id
}

resource "aws_security_group" "redis" {
  name        = "${var.name}-redis"
  description = "Valkey: only from the app"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "${var.name}-redis" }
}

resource "aws_vpc_security_group_ingress_rule" "redis_from_app" {
  security_group_id            = aws_security_group.redis.id
  description                  = "Valkey from the app"
  ip_protocol                  = "tcp"
  from_port                    = 6379
  to_port                      = 6379
  referenced_security_group_id = aws_security_group.app.id
}

# --- Who may call which service (Step 9.3b, D-051) -------------------------------------
# Every task has `app` (out to anywhere; let into the database and Valkey). The ones that
# listen also get one group saying who may call them:
#   internet -> CloudFront -> alb -> web_in:3000
#   web -> api_in:8002          (the api is internal: only the web's server calls it)
#   app -> store_in:8001        (web, api and worker call the store; nothing outside does)

# AWS's own list of CloudFront's addresses: the load balancer accepts nothing else.
data "aws_ec2_managed_prefix_list" "cloudfront" {
  name = "com.amazonaws.global.cloudfront.origin-facing"
}

resource "aws_security_group" "alb" {
  name        = "${var.name}-alb"
  description = "Load balancer: in only from CloudFront, out only to web"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "${var.name}-alb" }
}

resource "aws_vpc_security_group_ingress_rule" "alb_from_cloudfront" {
  security_group_id = aws_security_group.alb.id
  description       = "HTTP from CloudFront only"
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
  prefix_list_id    = data.aws_ec2_managed_prefix_list.cloudfront.id
}

resource "aws_vpc_security_group_egress_rule" "alb_to_web" {
  security_group_id            = aws_security_group.alb.id
  description                  = "To the web tasks"
  ip_protocol                  = "tcp"
  from_port                    = 3000
  to_port                      = 3000
  referenced_security_group_id = aws_security_group.web_in.id
}

resource "aws_security_group" "web_in" {
  name        = "${var.name}-web-in"
  description = "web: port 3000 from the load balancer"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "${var.name}-web-in" }
}

resource "aws_vpc_security_group_ingress_rule" "web_from_alb" {
  security_group_id            = aws_security_group.web_in.id
  description                  = "From the load balancer"
  ip_protocol                  = "tcp"
  from_port                    = 3000
  to_port                      = 3000
  referenced_security_group_id = aws_security_group.alb.id
}

resource "aws_security_group" "api_in" {
  name        = "${var.name}-api-in"
  description = "support-api: port 8002 from web only"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "${var.name}-api-in" }
}

resource "aws_vpc_security_group_ingress_rule" "api_from_web" {
  security_group_id            = aws_security_group.api_in.id
  description                  = "From the web's server"
  ip_protocol                  = "tcp"
  from_port                    = 8002
  to_port                      = 8002
  referenced_security_group_id = aws_security_group.web_in.id
}

resource "aws_security_group" "store_in" {
  name        = "${var.name}-store-in"
  description = "store-api: port 8001 from our own tasks only"
  vpc_id      = aws_vpc.main.id
  tags        = { Name = "${var.name}-store-in" }
}

resource "aws_vpc_security_group_ingress_rule" "store_from_app" {
  security_group_id            = aws_security_group.store_in.id
  description                  = "From web, api and worker"
  ip_protocol                  = "tcp"
  from_port                    = 8001
  to_port                      = 8001
  referenced_security_group_id = aws_security_group.app.id
}
