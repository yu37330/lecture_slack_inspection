"""講座向けアセット格納先・現在のCLI認証情報を使う合成の検査。"""
import json
import aws_cdk as cdk
from aws_cdk import assertions

from course_assets import CourseAssetStack, QUALIFIER, REGION
from stacks.infra_stack import InfraStack


def test_assets_only():
    app = cdk.App()
    stack = CourseAssetStack(app, "Pjt04AssetStaging",
                             env=cdk.Environment(account="111111111111",region=REGION),
                             synthesizer=cdk.BootstraplessSynthesizer())
    template = assertions.Template.from_stack(stack).to_json()
    resources = template["Resources"]
    assert sorted(x["Type"] for x in resources.values()) == [
        "AWS::ECR::Repository", "AWS::S3::Bucket", "AWS::S3::BucketPolicy"]
    bucket = next(x for x in resources.values() if x["Type"]=="AWS::S3::Bucket")
    repo = next(x for x in resources.values() if x["Type"]=="AWS::ECR::Repository")
    assert bucket["Properties"]["BucketName"] == "cdk-pjt04-assets-111111111111-ap-northeast-1"
    assert set(bucket["Properties"]["PublicAccessBlockConfiguration"].values()) == {True}
    assert bucket["Properties"]["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]["ServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256"
    assert repo["Properties"]["RepositoryName"] == "cdk-pjt04-container-assets-111111111111-ap-northeast-1"
    assert repo["Properties"]["ImageTagMutability"] == "IMMUTABLE"
    policy = repo["Properties"]["RepositoryPolicyText"]["Statement"]
    assert len(policy) == 1
    assert policy[0]["Principal"] == {"Service":"lambda.amazonaws.com"}
    assert set(policy[0]["Action"]) == {"ecr:BatchGetImage","ecr:GetDownloadUrlForLayer"}
    assert "AdministratorAccess" not in json.dumps(template)


def test_course_synth_uses_dedicated_image_assets():
    app = cdk.App()
    stack = InfraStack(app, "InfraStack",
                       env=cdk.Environment(account="111111111111", region=REGION),
                       synthesizer=cdk.CliCredentialsStackSynthesizer(qualifier=QUALIFIER))
    template = assertions.Template.from_stack(stack).to_json()
    image_functions = [r["Properties"] for r in template["Resources"].values()
                       if r["Type"]=="AWS::Lambda::Function" and r["Properties"].get("PackageType")=="Image"]
    assert len(image_functions) == 6
    for fn in image_functions:
        assert "cdk-pjt04-container-assets-111111111111-ap-northeast-1" in json.dumps(fn["Code"])
    assert not any(r["Type"] in ("AWS::IAM::User","AWS::IAM::AccessKey")
                   for r in template["Resources"].values())
    assert "AdministratorAccess" not in json.dumps(template)
    assembly = app.synth()
    artifact = assembly.get_stack_artifact(stack.artifact_id)
    properties = artifact.manifest.properties
    assert not properties.assume_role_arn
    assert not properties.cloud_formation_execution_role_arn
    assert not properties.requires_bootstrap_stack_version
