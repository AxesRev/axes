include "root" {
  path = find_in_parent_folders("root.hcl")
}

terraform {
  source = "../../../modules/ecr"
}

inputs = {
  repository_names = [
    "axes/langraph-server",
    "axes/slack-app",
    "axes/billing",
    "axes/tenant",
    "axes/integrations",
    "axes/graph-service",
    "axes/mcp-server",
  ]
}
