# AWS Resource Usage Analyzer & Cost Optimization Reporter

This is an **AWS Resource Usage Analyzer & Cost Optimization Reporter** that:

## Setup Instructions

### Prerequisites
- Python 3.6 or higher
- AWS CLI configured with appropriate credentials
- IAM permissions to read CloudWatch metrics and describe AWS resources

### Installation

1. Clone or download this repository
```bash
cd aws_analyser
```

2. Create a virtual environment
```bash
python3 -m venv venv
```

3. Activate the virtual environment
```bash
# On macOS/Linux:
source venv/bin/activate

# On Windows:
venv\Scripts\activate
```

4. Install required dependencies
```bash
pip install -r requirements.txt
```

### AWS Configuration

Ensure your AWS credentials are configured. You can set them up using:
```bash
aws configure
```

Or set environment variables:
```bash
export AWS_ACCESS_KEY_ID=your_access_key
export AWS_SECRET_ACCESS_KEY=your_secret_key
export AWS_DEFAULT_REGION=us-east-1
```

## What it does:

**Analyzes AWS resources** across all regions (or specified regions) to identify cost-saving opportunities by examining:
- EC2 instances, RDS databases, DocumentDB, Neptune, MemoryDB
- EBS volumes, Elastic IPs, Load Balancers, NAT Gateways
- Lambda functions, S3 buckets, ElastiCache, Elasticsearch
- ECS clusters, Redshift, SageMaker, EFS, FSx
- DynamoDB tables, CloudFront, Elastic Beanstalk

**Uses CloudWatch metrics** (CPU utilization, network usage, connections, requests) over a configurable lookback period (default: 7 days)

**Categorizes findings** into 4 priority groups:
1. 🛑 **Stop Immediately** - Nearly idle resources (e.g., <5% CPU)
2. ⬇️ **Downgrade Candidates** - Low usage resources that could use smaller instances
3. ⚠️ **Underutilized** - Moderate usage requiring review
4. 🗑️ **Cleanup Candidates** - Unattached/unused resources (stopped instances, unattached EBS volumes, empty S3 buckets, etc.)

**Calculates potential savings** - Estimates monthly cost for each resource and total potential savings

**Generates reports** in:
- Formatted console output
- JSON file (`aws_usage_report_YYYYMMDD_HHMMSS.json`)

## Usage:
```bash
python script.py --days 7 --regions us-east-1 us-west-2
```

The script runs analysis in parallel across regions for faster execution.
