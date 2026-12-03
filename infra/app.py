#!/usr/bin/env python3
import os

import aws_cdk as cdk

from stacks.infra_stack import InfraStack


app = cdk.App()
InfraStack(app, "InfraStack", env=cdk.Environment(
    account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region="ap-northeast-1",
))

app.synth()
