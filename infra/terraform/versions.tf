# Terraform and provider versions, and where the state lives (ADR-031).

terraform {
  # 1.10+ locks the S3 state with a lock file, so no DynamoDB table is needed.
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "~> 5.0"
    }
  }

  # One state file per environment (`agentspace/<env>.tfstate`) in one bucket whose name holds the account id, so
  # both are passed by `bootstrap.sh <env>` (`terraform init -backend-config=...`, ADR-040).
  backend "s3" {
    region       = "ap-southeast-1"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = var.region

  # Tags every resource, so the bill and the console show what belongs to agentspace.
  default_tags {
    tags = {
      app       = "agentspace"
      env       = var.env
      managedBy = "terraform"
    }
  }
}

# Reads its token from the CLOUDFLARE_API_TOKEN environment variable.
provider "cloudflare" {}
