#!/bin/bash
# deploy.sh - Package and deploy job_analyzer to AWS Lambda
# Usage: ./deploy.sh <lambda-function-name>
# Example: ./deploy.sh JobAnalyzer

set -e

FUNCTION_NAME=${1:-JobAnalyzer}
PACKAGE_DIR="package"
ZIP_FILE="job_analyzer.zip"

echo "==> Cleaning up previous build..."
rm -rf $PACKAGE_DIR $ZIP_FILE

echo "==> Installing dependencies..."
python3 -m pip install pymysql requests cryptography python-docx \
    --target $PACKAGE_DIR \
    --platform manylinux2014_x86_64 \
    --implementation cp \
    --python-version 3.13 \
    --only-binary=:all: \
    --quiet

echo "==> Copying Lambda function..."
cp lambda_function.py $PACKAGE_DIR/

echo "==> Creating zip package..."
cd $PACKAGE_DIR
zip -r ../$ZIP_FILE . -x "*.pyc" -x "*/__pycache__/*" > /dev/null
cd ..

echo "==> Package size: $(du -sh $ZIP_FILE | cut -f1)"

echo "==> Deploying to Lambda: $FUNCTION_NAME..."
aws lambda update-function-code \
    --function-name $FUNCTION_NAME \
    --zip-file fileb://$ZIP_FILE \
    --region ca-central-1

echo "==> Done."›