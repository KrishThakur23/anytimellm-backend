#!/bin/bash
# Run in AWS CloudShell in the same account as the Mumbai backend.
set -euo pipefail
export AWS_DEFAULT_REGION=ap-south-1 AWS_REGION=ap-south-1 AWS_PAGER=""
instance=${1:?Pass the Mumbai EC2 instance ID}
profile=AnytimeLLMBackupWriter
existing=$(aws ec2 describe-instances --instance-ids "$instance" --query 'Reservations[0].Instances[0].IamInstanceProfile.Arn' --output text)
if [[ $existing != None && $existing != *:instance-profile/$profile ]]; then
    echo "Stopped. This instance already has a different profile." >&2
    exit 1
fi
aws cloudformation deploy --template-file "$(dirname "$0")/s3.yaml" --stack-name AnytimeLLMBackups --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset
if [[ $existing == None ]]; then
    for delay in 1 5 10 20 30; do
        sleep "$delay"
        if aws ec2 associate-iam-instance-profile --instance-id "$instance" --iam-instance-profile Name="$profile" --query 'IamInstanceProfileAssociation.State' --output text; then
            break
        fi
    done
fi
attached=$(aws ec2 describe-iam-instance-profile-associations --filters "Name=instance-id,Values=$instance" "Name=state,Values=associating,associated" --query 'IamInstanceProfileAssociations[0].IamInstanceProfile.Arn' --output text)
[[ $attached == *:instance-profile/$profile ]] || { echo "Profile attachment not verified." >&2; exit 1; }
echo "Profile attached or associating. Check the next S3 upload from EC2."
