#!/usr/bin/env python3
"""
AWS Resource Usage Analyzer & Cost Optimization Reporter
Analyzes AWS resources across all regions and provides actionable recommendations
"""

import boto3
import argparse
from datetime import datetime, timedelta, timezone
from collections import defaultdict
import json
from concurrent.futures import ThreadPoolExecutor, as_completed

class AWSUsageAnalyzer:
    def __init__(self, days_lookback=7):
        self.days_lookback = days_lookback
        self.cloudwatch = None
        self.results = {
            'stop_immediately': [],
            'downgrade_candidates': [],
            'underutilized': [],
            'cleanup_candidates': [],
            'total_potential_savings': 0
        }
        
    def get_all_regions(self):
        """Get all enabled AWS regions"""
        ec2 = boto3.client('ec2', region_name='us-east-1')
        regions = ec2.describe_regions()['Regions']
        return [region['RegionName'] for region in regions]
    
    def analyze_ec2_instances(self, region):
        """Analyze EC2 instances for usage and optimization"""
        
        ec2 = boto3.client('ec2', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name=region)
        
        instances = ec2.describe_instances()
        
        for reservation in instances['Reservations']:
            for instance in reservation['Instances']:
                if instance['State']['Name'] == 'stopped':
                    self._add_stopped_instance(instance, region)
                elif instance['State']['Name'] == 'running':
                    self._analyze_running_instance(instance, region, cloudwatch, ec2)
    
    def _analyze_running_instance(self, instance, region, cloudwatch, ec2):
        """Analyze running instance CPU and network usage"""
        instance_id = instance['InstanceId']
        instance_type = instance['InstanceType']
        launch_time = instance['LaunchTime']
        
        # Get CPU utilization
        cpu_stats = cloudwatch.get_metric_statistics(
            Namespace='AWS/EC2',
            MetricName='CPUUtilization',
            Dimensions=[{'Name': 'InstanceId', 'Value': instance_id}],
            StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
            EndTime=datetime.now(timezone.utc),
            Period=3600,
            Statistics=['Average', 'Maximum']
        )
        
        # Get network usage
        network_in = cloudwatch.get_metric_statistics(
            Namespace='AWS/EC2',
            MetricName='NetworkIn',
            Dimensions=[{'Name': 'InstanceId', 'Value': instance_id}],
            StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
            EndTime=datetime.now(timezone.utc),
            Period=3600,
            Statistics=['Sum']
        )
        
        if cpu_stats['Datapoints']:
            avg_cpu = sum(dp['Average'] for dp in cpu_stats['Datapoints']) / len(cpu_stats['Datapoints'])
            max_cpu = max(dp['Maximum'] for dp in cpu_stats['Datapoints'])
            
            name_tag = next((tag['Value'] for tag in instance.get('Tags', []) if tag['Key'] == 'Name'), 'N/A')
            
            monthly_cost = self._estimate_ec2_cost(instance_type)
            
            # STOP: Very low usage (< 5% CPU average)
            if avg_cpu < 5 and max_cpu < 20:
                self.results['stop_immediately'].append({
                    'resource_type': 'EC2 Instance',
                    'resource_id': instance_id,
                    'name': name_tag,
                    'region': region,
                    'instance_type': instance_type,
                    'avg_cpu': f"{avg_cpu:.2f}%",
                    'max_cpu': f"{max_cpu:.2f}%",
                    'running_days': (datetime.now(launch_time.tzinfo) - launch_time).days,
                    'monthly_cost': f"${monthly_cost:.2f}",
                    'action': '🛑 STOP - Nearly idle for {} days'.format(self.days_lookback),
                    'potential_savings': f"${monthly_cost:.2f}/month"
                })
                self.results['total_potential_savings'] += monthly_cost
            
            # DOWNGRADE: Low but some usage (5-15% CPU average)
            elif avg_cpu < 15 and max_cpu < 40:
                smaller_type = self._suggest_smaller_instance(instance_type)
                savings = monthly_cost * 0.5  # Approximate 50% savings
                
                self.results['downgrade_candidates'].append({
                    'resource_type': 'EC2 Instance',
                    'resource_id': instance_id,
                    'name': name_tag,
                    'region': region,
                    'current_type': instance_type,
                    'avg_cpu': f"{avg_cpu:.2f}%",
                    'max_cpu': f"{max_cpu:.2f}%",
                    'current_cost': f"${monthly_cost:.2f}/month",
                    'action': f'⬇️ DOWNGRADE to {smaller_type}',
                    'suggested_type': smaller_type,
                    'potential_savings': f"${savings:.2f}/month"
                })
                self.results['total_potential_savings'] += savings
            
            # UNDERUTILIZED: Moderate usage but could optimize
            elif avg_cpu < 30:
                self.results['underutilized'].append({
                    'resource_type': 'EC2 Instance',
                    'resource_id': instance_id,
                    'name': name_tag,
                    'region': region,
                    'instance_type': instance_type,
                    'avg_cpu': f"{avg_cpu:.2f}%",
                    'max_cpu': f"{max_cpu:.2f}%",
                    'monthly_cost': f"${monthly_cost:.2f}",
                    'action': '⚠️ REVIEW - Consider scheduling or right-sizing',
                    'recommendation': 'Review workload patterns or consider Reserved Instances'
                })
    
    def _add_stopped_instance(self, instance, region):
        """Add stopped instances to cleanup candidates"""
        instance_id = instance['InstanceId']
        instance_type = instance['InstanceType']
        name_tag = next((tag['Value'] for tag in instance.get('Tags', []) if tag['Key'] == 'Name'), 'N/A')
        
        stop_time = instance.get('StateTransitionReason', '')
        
        self.results['cleanup_candidates'].append({
            'resource_type': 'EC2 Instance (Stopped)',
            'resource_id': instance_id,
            'name': name_tag,
            'region': region,
            'instance_type': instance_type,
            'state': 'stopped',
            'action': '🗑️ TERMINATE if not needed',
            'note': 'Still incurring EBS storage costs',
            'state_info': stop_time
        })
    
    def analyze_rds_instances(self, region):
        """Analyze RDS instances for usage"""
        
        rds = boto3.client('rds', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name=region)
        
        try:
            instances = rds.describe_db_instances()
            
            for db in instances['DBInstances']:
                db_id = db['DBInstanceIdentifier']
                db_class = db['DBInstanceClass']
                engine = db['Engine']
                
                # Check if Aurora Serverless
                is_serverless = 'ServerlessV2ScalingConfiguration' in db or db.get('EngineMode') == 'serverless'
                
                # Get database connections
                connections = cloudwatch.get_metric_statistics(
                    Namespace='AWS/RDS',
                    MetricName='DatabaseConnections',
                    Dimensions=[{'Name': 'DBInstanceIdentifier', 'Value': db_id}],
                    StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                    EndTime=datetime.now(timezone.utc),
                    Period=3600,
                    Statistics=['Average', 'Maximum']
                )
                
                # Get CPU utilization
                cpu_stats = cloudwatch.get_metric_statistics(
                    Namespace='AWS/RDS',
                    MetricName='CPUUtilization',
                    Dimensions=[{'Name': 'DBInstanceIdentifier', 'Value': db_id}],
                    StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                    EndTime=datetime.now(timezone.utc),
                    Period=3600,
                    Statistics=['Average', 'Maximum']
                )
                
                if connections['Datapoints'] and cpu_stats['Datapoints']:
                    avg_connections = sum(dp['Average'] for dp in connections['Datapoints']) / len(connections['Datapoints'])
                    avg_cpu = sum(dp['Average'] for dp in cpu_stats['Datapoints']) / len(cpu_stats['Datapoints'])
                    max_cpu = max(dp['Maximum'] for dp in cpu_stats['Datapoints'])
                    
                    monthly_cost = self._estimate_rds_cost(db_class, engine)
                    
                    db_type = f"{engine} {'(Aurora Serverless)' if is_serverless else ''}"
                    
                    # Very low usage
                    if avg_connections < 1 and avg_cpu < 10:
                        self.results['stop_immediately'].append({
                            'resource_type': 'RDS Instance',
                            'resource_id': db_id,
                            'region': region,
                            'instance_class': db_class,
                            'engine': db_type,
                            'avg_connections': f"{avg_connections:.2f}",
                            'avg_cpu': f"{avg_cpu:.2f}%",
                            'monthly_cost': f"${monthly_cost:.2f}",
                            'action': '🛑 STOP or DELETE - Nearly zero connections',
                            'potential_savings': f"${monthly_cost:.2f}/month"
                        })
                        self.results['total_potential_savings'] += monthly_cost
                    
                    # Low usage
                    elif avg_cpu < 20 and max_cpu < 50:
                        smaller_class = self._suggest_smaller_rds(db_class)
                        savings = monthly_cost * 0.5
                        
                        self.results['downgrade_candidates'].append({
                            'resource_type': 'RDS Instance',
                            'resource_id': db_id,
                            'region': region,
                            'current_class': db_class,
                            'engine': db_type,
                            'avg_connections': f"{avg_connections:.2f}",
                            'avg_cpu': f"{avg_cpu:.2f}%",
                            'current_cost': f"${monthly_cost:.2f}/month",
                            'action': f'⬇️ DOWNGRADE to {smaller_class}' + (' or use Aurora Serverless v2' if 'aurora' in engine.lower() and not is_serverless else ''),
                            'suggested_class': smaller_class,
                            'potential_savings': f"${savings:.2f}/month"
                        })
                        self.results['total_potential_savings'] += savings
        except Exception as e:
            print(f"Error analyzing RDS in {region}: {str(e)}")
    
    def analyze_documentdb(self, region):
        """Analyze DocumentDB clusters"""
        
        docdb = boto3.client('docdb', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name=region)
        
        try:
            clusters = docdb.describe_db_clusters()
            
            for cluster in clusters['DBClusters']:
                cluster_id = cluster['DBClusterIdentifier']
                
                # Get cluster instances
                instances = docdb.describe_db_instances(
                    Filters=[{'Name': 'db-cluster-id', 'Values': [cluster_id]}]
                )
                
                for instance in instances['DBInstances']:
                    instance_id = instance['DBInstanceIdentifier']
                    
                    # Get connections
                    connections = cloudwatch.get_metric_statistics(
                        Namespace='AWS/DocDB',
                        MetricName='DatabaseConnections',
                        Dimensions=[{'Name': 'DBInstanceIdentifier', 'Value': instance_id}],
                        StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                        EndTime=datetime.now(timezone.utc),
                        Period=3600,
                        Statistics=['Average']
                    )
                    
                    # Get CPU
                    cpu_stats = cloudwatch.get_metric_statistics(
                        Namespace='AWS/DocDB',
                        MetricName='CPUUtilization',
                        Dimensions=[{'Name': 'DBInstanceIdentifier', 'Value': instance_id}],
                        StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                        EndTime=datetime.now(timezone.utc),
                        Period=3600,
                        Statistics=['Average']
                    )
                    
                    if connections['Datapoints'] and cpu_stats['Datapoints']:
                        avg_connections = sum(dp['Average'] for dp in connections['Datapoints']) / len(connections['Datapoints'])
                        avg_cpu = sum(dp['Average'] for dp in cpu_stats['Datapoints']) / len(cpu_stats['Datapoints'])
                        
                        monthly_cost = self._estimate_rds_cost(instance['DBInstanceClass'], 'documentdb')
                        
                        if avg_connections < 1 and avg_cpu < 10:
                            self.results['stop_immediately'].append({
                                'resource_type': 'DocumentDB Instance',
                                'resource_id': instance_id,
                                'cluster': cluster_id,
                                'region': region,
                                'instance_class': instance['DBInstanceClass'],
                                'avg_connections': f"{avg_connections:.2f}",
                                'avg_cpu': f"{avg_cpu:.2f}%",
                                'monthly_cost': f"${monthly_cost:.2f}",
                                'action': '🛑 DELETE - Nearly zero connections',
                                'potential_savings': f"${monthly_cost:.2f}/month"
                            })
                            self.results['total_potential_savings'] += monthly_cost
        except Exception as e:
            print(f"Error analyzing DocumentDB in {region}: {str(e)}")
    
    def analyze_neptune(self, region):
        """Analyze Neptune graph databases"""
        
        neptune = boto3.client('neptune', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name=region)
        
        try:
            clusters = neptune.describe_db_clusters()
            
            for cluster in clusters['DBClusters']:
                cluster_id = cluster['DBClusterIdentifier']
                
                # Get instances
                instances = neptune.describe_db_instances(
                    Filters=[{'Name': 'db-cluster-id', 'Values': [cluster_id]}]
                )
                
                for instance in instances['DBInstances']:
                    instance_id = instance['DBInstanceIdentifier']
                    
                    # Get Gremlin/SPARQL requests
                    requests = cloudwatch.get_metric_statistics(
                        Namespace='AWS/Neptune',
                        MetricName='GremlinRequestsPerSec',
                        Dimensions=[{'Name': 'DBInstanceIdentifier', 'Value': instance_id}],
                        StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                        EndTime=datetime.now(timezone.utc),
                        Period=3600,
                        Statistics=['Average']
                    )
                    
                    cpu_stats = cloudwatch.get_metric_statistics(
                        Namespace='AWS/Neptune',
                        MetricName='CPUUtilization',
                        Dimensions=[{'Name': 'DBInstanceIdentifier', 'Value': instance_id}],
                        StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                        EndTime=datetime.now(timezone.utc),
                        Period=3600,
                        Statistics=['Average']
                    )
                    
                    avg_requests = sum(dp['Average'] for dp in requests['Datapoints']) / len(requests['Datapoints']) if requests['Datapoints'] else 0
                    avg_cpu = sum(dp['Average'] for dp in cpu_stats['Datapoints']) / len(cpu_stats['Datapoints']) if cpu_stats['Datapoints'] else 0
                    
                    monthly_cost = self._estimate_rds_cost(instance['DBInstanceClass'], 'neptune')
                    
                    if avg_requests < 0.1 and avg_cpu < 10:
                        self.results['stop_immediately'].append({
                            'resource_type': 'Neptune Instance',
                            'resource_id': instance_id,
                            'cluster': cluster_id,
                            'region': region,
                            'instance_class': instance['DBInstanceClass'],
                            'avg_requests_per_sec': f"{avg_requests:.4f}",
                            'avg_cpu': f"{avg_cpu:.2f}%",
                            'monthly_cost': f"${monthly_cost:.2f}",
                            'action': '🛑 DELETE - Nearly zero requests',
                            'potential_savings': f"${monthly_cost:.2f}/month"
                        })
                        self.results['total_potential_savings'] += monthly_cost
        except Exception as e:
            print(f"Error analyzing Neptune in {region}: {str(e)}")
    
    def analyze_memorydb(self, region):
        """Analyze MemoryDB for Redis clusters"""
        
        memorydb = boto3.client('memorydb', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name=region)
        
        try:
            clusters = memorydb.describe_clusters()
            
            for cluster in clusters['Clusters']:
                cluster_name = cluster['Name']
                
                # Get CPU utilization
                cpu_stats = cloudwatch.get_metric_statistics(
                    Namespace='AWS/MemoryDB',
                    MetricName='CPUUtilization',
                    Dimensions=[{'Name': 'ClusterName', 'Value': cluster_name}],
                    StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                    EndTime=datetime.now(timezone.utc),
                    Period=3600,
                    Statistics=['Average']
                )
                
                if cpu_stats['Datapoints']:
                    avg_cpu = sum(dp['Average'] for dp in cpu_stats['Datapoints']) / len(cpu_stats['Datapoints'])
                    
                    node_type = cluster['NodeType']
                    num_nodes = cluster['NumberOfShards'] * (1 + cluster.get('ReplicasPerShard', 0))
                    monthly_cost = self._estimate_elasticache_cost(node_type) * num_nodes
                    
                    if avg_cpu < 10:
                        self.results['downgrade_candidates'].append({
                            'resource_type': 'MemoryDB Cluster',
                            'resource_id': cluster_name,
                            'region': region,
                            'node_type': node_type,
                            'num_nodes': num_nodes,
                            'avg_cpu': f"{avg_cpu:.2f}%",
                            'monthly_cost': f"${monthly_cost:.2f}",
                            'action': '⬇️ DOWNGRADE - Consider smaller node type or reduce shards',
                            'potential_savings': f"${monthly_cost * 0.5:.2f}/month"
                        })
                        self.results['total_potential_savings'] += monthly_cost * 0.5
        except Exception as e:
            print(f"Error analyzing MemoryDB in {region}: {str(e)}")
    
    def analyze_ebs_volumes(self, region):
        """Find unattached EBS volumes"""
        
        ec2 = boto3.client('ec2', region_name=region)
        
        volumes = ec2.describe_volumes(
            Filters=[{'Name': 'status', 'Values': ['available']}]
        )
        
        for volume in volumes['Volumes']:
            monthly_cost = self._calculate_ebs_cost(volume)
            
            self.results['cleanup_candidates'].append({
                'resource_type': 'EBS Volume (Unattached)',
                'resource_id': volume['VolumeId'],
                'region': region,
                'size': f"{volume['Size']} GB",
                'type': volume['VolumeType'],
                'created': volume['CreateTime'].strftime('%Y-%m-%d'),
                'monthly_cost': f"${monthly_cost:.2f}",
                'action': '🗑️ DELETE if not needed',
                'potential_savings': f"${monthly_cost:.2f}/month"
            })
            self.results['total_potential_savings'] += monthly_cost
    
    def analyze_elastic_ips(self, region):
        """Find unattached Elastic IPs"""
        
        ec2 = boto3.client('ec2', region_name=region)
        
        addresses = ec2.describe_addresses()
        
        for addr in addresses['Addresses']:
            if 'InstanceId' not in addr and 'NetworkInterfaceId' not in addr:
                monthly_cost = 3.60  # $0.005/hour
                
                self.results['cleanup_candidates'].append({
                    'resource_type': 'Elastic IP (Unallocated)',
                    'resource_id': addr.get('AllocationId', 'N/A'),
                    'public_ip': addr['PublicIp'],
                    'region': region,
                    'monthly_cost': f"${monthly_cost:.2f}",
                    'action': '🗑️ RELEASE - Not attached to any resource',
                    'potential_savings': f"${monthly_cost:.2f}/month"
                })
                self.results['total_potential_savings'] += monthly_cost
    
    def analyze_load_balancers(self, region):
        """Analyze load balancers with no targets"""
        
        elbv2 = boto3.client('elbv2', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name=region)
        
        try:
            lbs = elbv2.describe_load_balancers()
            
            for lb in lbs['LoadBalancers']:
                lb_arn = lb['LoadBalancerArn']
                lb_name = lb['LoadBalancerName']
                
                # Get target groups
                target_groups = elbv2.describe_target_groups(LoadBalancerArn=lb_arn)
                
                healthy_targets = 0
                for tg in target_groups['TargetGroups']:
                    health = elbv2.describe_target_health(TargetGroupArn=tg['TargetGroupArn'])
                    healthy_targets += sum(1 for t in health['TargetHealthDescriptions'] if t['TargetHealth']['State'] == 'healthy')
                
                # Get request count
                requests = cloudwatch.get_metric_statistics(
                    Namespace='AWS/ApplicationELB' if lb['Type'] == 'application' else 'AWS/NetworkELB',
                    MetricName='RequestCount' if lb['Type'] == 'application' else 'ProcessedBytes',
                    Dimensions=[{'Name': 'LoadBalancer', 'Value': lb['LoadBalancerArn'].split('/')[-3] + '/' + lb['LoadBalancerArn'].split('/')[-2] + '/' + lb['LoadBalancerArn'].split('/')[-1]}],
                    StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                    EndTime=datetime.now(timezone.utc),
                    Period=86400,
                    Statistics=['Sum']
                )
                
                total_requests = sum(dp['Sum'] for dp in requests['Datapoints']) if requests['Datapoints'] else 0
                monthly_cost = 16.20 if lb['Type'] == 'application' else 19.80  # Base ALB/NLB cost
                
                if healthy_targets == 0:
                    self.results['stop_immediately'].append({
                        'resource_type': f"{lb['Type'].upper()} Load Balancer",
                        'resource_id': lb_name,
                        'region': region,
                        'healthy_targets': 0,
                        'monthly_cost': f"${monthly_cost:.2f}",
                        'action': '🛑 DELETE - No healthy targets',
                        'potential_savings': f"${monthly_cost:.2f}/month"
                    })
                    self.results['total_potential_savings'] += monthly_cost
                
                elif total_requests < 1000:  # Very low traffic
                    self.results['underutilized'].append({
                        'resource_type': f"{lb['Type'].upper()} Load Balancer",
                        'resource_id': lb_name,
                        'region': region,
                        'healthy_targets': healthy_targets,
                        'total_requests_7d': int(total_requests),
                        'monthly_cost': f"${monthly_cost:.2f}",
                        'action': '⚠️ REVIEW - Very low traffic, consider alternatives'
                    })
        except Exception as e:
            print(f"Error analyzing Load Balancers in {region}: {str(e)}")
    
    def analyze_nat_gateways(self, region):
        """Analyze NAT Gateways for usage"""
        
        ec2 = boto3.client('ec2', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name=region)
        
        nat_gateways = ec2.describe_nat_gateways(
            Filters=[{'Name': 'state', 'Values': ['available']}]
        )
        
        for nat in nat_gateways['NatGateways']:
            nat_id = nat['NatGatewayId']
            
            # Get bytes processed
            bytes_out = cloudwatch.get_metric_statistics(
                Namespace='AWS/NATGateway',
                MetricName='BytesOutToDestination',
                Dimensions=[{'Name': 'NatGatewayId', 'Value': nat_id}],
                StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                EndTime=datetime.now(timezone.utc),
                Period=86400,
                Statistics=['Sum']
            )
            
            total_bytes = sum(dp['Sum'] for dp in bytes_out['Datapoints']) if bytes_out['Datapoints'] else 0
            total_gb = total_bytes / (1024**3)
            
            monthly_cost = 32.40 + (total_gb * 4 * 0.045)  # $0.045/hour + data processing
            
            if total_gb < 1:  # Less than 1GB in the period
                self.results['stop_immediately'].append({
                    'resource_type': 'NAT Gateway',
                    'resource_id': nat_id,
                    'region': region,
                    'subnet': nat['SubnetId'],
                    'data_processed_7d': f"{total_gb:.2f} GB",
                    'monthly_cost': f"${monthly_cost:.2f}",
                    'action': '🛑 DELETE - Minimal usage, consider VPC endpoints or instance NAT',
                    'potential_savings': f"${monthly_cost:.2f}/month"
                })
                self.results['total_potential_savings'] += monthly_cost
            elif total_gb < 100:
                self.results['underutilized'].append({
                    'resource_type': 'NAT Gateway',
                    'resource_id': nat_id,
                    'region': region,
                    'subnet': nat['SubnetId'],
                    'data_processed_7d': f"{total_gb:.2f} GB",
                    'monthly_cost': f"${monthly_cost:.2f}",
                    'action': '⚠️ REVIEW - Low usage, consider consolidation or VPC endpoints'
                })
    
    def analyze_lambda_functions(self, region):
        """Analyze Lambda functions for usage"""
        
        lambda_client = boto3.client('lambda', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name=region)
        
        try:
            functions = lambda_client.list_functions()
            
            for func in functions['Functions']:
                func_name = func['FunctionName']
                
                # Get invocation count
                invocations = cloudwatch.get_metric_statistics(
                    Namespace='AWS/Lambda',
                    MetricName='Invocations',
                    Dimensions=[{'Name': 'FunctionName', 'Value': func_name}],
                    StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                    EndTime=datetime.now(timezone.utc),
                    Period=86400,
                    Statistics=['Sum']
                )
                
                total_invocations = sum(dp['Sum'] for dp in invocations['Datapoints']) if invocations['Datapoints'] else 0
                
                if total_invocations == 0:
                    self.results['cleanup_candidates'].append({
                        'resource_type': 'Lambda Function',
                        'resource_id': func_name,
                        'region': region,
                        'runtime': func['Runtime'],
                        'memory': f"{func['MemorySize']} MB",
                        'last_modified': func['LastModified'],
                        'invocations_7d': 0,
                        'action': '🗑️ DELETE - No invocations in last {} days'.format(self.days_lookback)
                    })
        except Exception as e:
            print(f"Error analyzing Lambda in {region}: {str(e)}")
    
    def analyze_s3_buckets(self, region):
        """Analyze S3 buckets (only in us-east-1 as S3 is global)"""
        if region != 'us-east-1':
            return
        
        
        s3 = boto3.client('s3', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name='us-east-1')
        
        try:
            buckets = s3.list_buckets()
            
            for bucket in buckets['Buckets']:
                bucket_name = bucket['Name']
                
                try:
                    # Get actual size by listing objects (more accurate than CloudWatch)
                    total_size = 0
                    object_count = 0
                    
                    try:
                        paginator = s3.get_paginator('list_objects_v2')
                        pages = paginator.paginate(Bucket=bucket_name)
                        
                        for page in pages:
                            if 'Contents' in page:
                                for obj in page['Contents']:
                                    total_size += obj['Size']
                                    object_count += 1
                            # Limit to 10k objects for performance
                            if object_count >= 10000:
                                break
                    except:
                        pass  # Can't access bucket
                    
                    bucket_size_gb = total_size / (1024**3)
                    
                    # Get request count
                    requests = cloudwatch.get_metric_statistics(
                        Namespace='AWS/S3',
                        MetricName='AllRequests',
                        Dimensions=[{'Name': 'BucketName', 'Value': bucket_name}],
                        StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                        EndTime=datetime.now(timezone.utc),
                        Period=86400,
                        Statistics=['Sum']
                    )
                    
                    total_requests = sum(dp['Sum'] for dp in requests['Datapoints']) if requests['Datapoints'] else 0
                    monthly_cost = bucket_size_gb * 0.023
                    
                    # Only flag empty buckets
                    if bucket_size_gb < 0.001 and total_requests < 10 and object_count == 0:
                        self.results['cleanup_candidates'].append({
                            'resource_type': 'S3 Bucket',
                            'resource_id': bucket_name,
                            'region': 'global',
                            'size': f"{bucket_size_gb:.6f} GB",
                            'objects': object_count,
                            'requests_7d': int(total_requests),
                            'estimated_monthly_cost': f"${monthly_cost:.4f}",
                            'action': '🗑️ DELETE - Empty bucket'
                        })
                    elif bucket_size_gb > 0 and total_requests < 5:
                        self.results['underutilized'].append({
                            'resource_type': 'S3 Bucket',
                            'resource_id': bucket_name,
                            'region': 'global',
                            'size': f"{bucket_size_gb:.2f} GB",
                            'objects': f"{object_count}+" if object_count >= 10000 else object_count,
                            'requests_7d': int(total_requests),
                            'estimated_monthly_cost': f"${monthly_cost:.2f}",
                            'action': '⚠️ REVIEW - Data present but low requests'
                        })
                except:
                    pass
        except:
            pass
    
    def analyze_elasticache(self, region):
        """Analyze ElastiCache clusters"""
        
        elasticache = boto3.client('elasticache', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name=region)
        
        try:
            clusters = elasticache.describe_cache_clusters()
            
            for cluster in clusters['CacheClusters']:
                cluster_id = cluster['CacheClusterId']
                node_type = cluster['CacheNodeType']
                
                # Get CPU utilization
                cpu_stats = cloudwatch.get_metric_statistics(
                    Namespace='AWS/ElastiCache',
                    MetricName='CPUUtilization',
                    Dimensions=[{'Name': 'CacheClusterId', 'Value': cluster_id}],
                    StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                    EndTime=datetime.now(timezone.utc),
                    Period=3600,
                    Statistics=['Average', 'Maximum']
                )
                
                if cpu_stats['Datapoints']:
                    avg_cpu = sum(dp['Average'] for dp in cpu_stats['Datapoints']) / len(cpu_stats['Datapoints'])
                    max_cpu = max(dp['Maximum'] for dp in cpu_stats['Datapoints'])
                    
                    monthly_cost = self._estimate_elasticache_cost(node_type)
                    
                    if avg_cpu < 10:
                        self.results['downgrade_candidates'].append({
                            'resource_type': 'ElastiCache Cluster',
                            'resource_id': cluster_id,
                            'region': region,
                            'node_type': node_type,
                            'engine': cluster['Engine'],
                            'avg_cpu': f"{avg_cpu:.2f}%",
                            'max_cpu': f"{max_cpu:.2f}%",
                            'current_cost': f"${monthly_cost:.2f}/month",
                            'action': '⬇️ DOWNGRADE - Consider smaller node type',
                            'potential_savings': f"${monthly_cost * 0.5:.2f}/month"
                        })
                        self.results['total_potential_savings'] += monthly_cost * 0.5
        except Exception as e:
            print(f"Error analyzing ElastiCache in {region}: {str(e)}")
    
    def analyze_elasticsearch(self, region):
        """Analyze Elasticsearch/OpenSearch domains"""
        
        es = boto3.client('es', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name=region)
        
        try:
            domains = es.list_domain_names()
            
            for domain in domains['DomainNames']:
                domain_name = domain['DomainName']
                domain_info = es.describe_elasticsearch_domain(DomainName=domain_name)
                
                # Get cluster metrics
                cpu_stats = cloudwatch.get_metric_statistics(
                    Namespace='AWS/ES',
                    MetricName='CPUUtilization',
                    Dimensions=[
                        {'Name': 'DomainName', 'Value': domain_name},
                        {'Name': 'ClientId', 'Value': boto3.client('sts').get_caller_identity()['Account']}
                    ],
                    StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                    EndTime=datetime.now(timezone.utc),
                    Period=3600,
                    Statistics=['Average']
                )
                
                if cpu_stats['Datapoints']:
                    avg_cpu = sum(dp['Average'] for dp in cpu_stats['Datapoints']) / len(cpu_stats['Datapoints'])
                    
                    if avg_cpu < 15:
                        self.results['underutilized'].append({
                            'resource_type': 'Elasticsearch Domain',
                            'resource_id': domain_name,
                            'region': region,
                            'avg_cpu': f"{avg_cpu:.2f}%",
                            'action': '⚠️ REVIEW - Low CPU, consider downsizing'
                        })
        except Exception as e:
            print(f"Error analyzing Elasticsearch in {region}: {str(e)}")
    
    def analyze_ecs_clusters(self, region):
        """Analyze ECS clusters and services"""
        
        ecs = boto3.client('ecs', region_name=region)
        
        try:
            clusters = ecs.list_clusters()
            
            for cluster_arn in clusters['clusterArns']:
                cluster_name = cluster_arn.split('/')[-1]
                
                services = ecs.list_services(cluster=cluster_arn)
                
                if not services['serviceArns']:
                    self.results['cleanup_candidates'].append({
                        'resource_type': 'ECS Cluster',
                        'resource_id': cluster_name,
                        'region': region,
                        'services': 0,
                        'action': '🗑️ DELETE - No services running'
                    })
                else:
                    # Check service task counts
                    for service_arn in services['serviceArns']:
                        service_info = ecs.describe_services(
                            cluster=cluster_arn,
                            services=[service_arn]
                        )
                        
                        for service in service_info['services']:
                            if service['runningCount'] == 0 and service['desiredCount'] == 0:
                                self.results['cleanup_candidates'].append({
                                    'resource_type': 'ECS Service',
                                    'resource_id': service['serviceName'],
                                    'cluster': cluster_name,
                                    'region': region,
                                    'running_tasks': 0,
                                    'action': '🗑️ DELETE - No tasks running'
                                })
        except Exception as e:
            print(f"Error analyzing ECS in {region}: {str(e)}")
    
    def analyze_redshift(self, region):
        """Analyze Redshift clusters"""
        
        redshift = boto3.client('redshift', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name=region)
        
        try:
            clusters = redshift.describe_clusters()
            
            for cluster in clusters['Clusters']:
                cluster_id = cluster['ClusterIdentifier']
                
                # Get CPU utilization
                cpu_stats = cloudwatch.get_metric_statistics(
                    Namespace='AWS/Redshift',
                    MetricName='CPUUtilization',
                    Dimensions=[{'Name': 'ClusterIdentifier', 'Value': cluster_id}],
                    StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                    EndTime=datetime.now(timezone.utc),
                    Period=3600,
                    Statistics=['Average']
                )
                
                # Get database connections
                connections = cloudwatch.get_metric_statistics(
                    Namespace='AWS/Redshift',
                    MetricName='DatabaseConnections',
                    Dimensions=[{'Name': 'ClusterIdentifier', 'Value': cluster_id}],
                    StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                    EndTime=datetime.now(timezone.utc),
                    Period=3600,
                    Statistics=['Average']
                )
                
                if cpu_stats['Datapoints'] and connections['Datapoints']:
                    avg_cpu = sum(dp['Average'] for dp in cpu_stats['Datapoints']) / len(cpu_stats['Datapoints'])
                    avg_connections = sum(dp['Average'] for dp in connections['Datapoints']) / len(connections['Datapoints'])
                    
                    node_type = cluster['NodeType']
                    monthly_cost = self._estimate_redshift_cost(node_type, cluster['NumberOfNodes'])
                    
                    if avg_cpu < 10 and avg_connections < 2:
                        self.results['stop_immediately'].append({
                            'resource_type': 'Redshift Cluster',
                            'resource_id': cluster_id,
                            'region': region,
                            'node_type': node_type,
                            'nodes': cluster['NumberOfNodes'],
                            'avg_cpu': f"{avg_cpu:.2f}%",
                            'avg_connections': f"{avg_connections:.2f}",
                            'monthly_cost': f"${monthly_cost:.2f}",
                            'action': '🛑 PAUSE or DELETE - Very low usage',
                            'potential_savings': f"${monthly_cost:.2f}/month"
                        })
                        self.results['total_potential_savings'] += monthly_cost
        except Exception as e:
            print(f"Error analyzing Redshift in {region}: {str(e)}")
    
    def _estimate_elasticache_cost(self, node_type):
        """Estimate ElastiCache monthly cost"""
        costs = {
            'cache.t3.micro': 12.41, 'cache.t3.small': 24.82, 'cache.t3.medium': 49.64,
            'cache.m5.large': 122.47, 'cache.m5.xlarge': 244.94,
            'cache.r5.large': 153.58, 'cache.r5.xlarge': 307.15,
        }
        return costs.get(node_type, 100.0)
    
    def _estimate_redshift_cost(self, node_type, num_nodes):
        """Estimate Redshift monthly cost"""
        costs_per_node = {
            'dc2.large': 180.00, 'dc2.8xlarge': 4800.00,
            'ra3.xlplus': 1086.00, 'ra3.4xlarge': 3261.00,
        }
        return costs_per_node.get(node_type, 500.0) * num_nodes
    
    def analyze_sagemaker(self, region):
        """Analyze SageMaker notebook instances and endpoints"""
        
        sagemaker = boto3.client('sagemaker', region_name=region)
        
        try:
            # Check notebook instances
            notebooks = sagemaker.list_notebook_instances()
            for nb in notebooks['NotebookInstances']:
                if nb['NotebookInstanceStatus'] == 'Stopped':
                    self.results['cleanup_candidates'].append({
                        'resource_type': 'SageMaker Notebook (Stopped)',
                        'resource_id': nb['NotebookInstanceName'],
                        'region': region,
                        'instance_type': nb['InstanceType'],
                        'action': '🗑️ DELETE if not needed - Still incurs EBS costs'
                    })
                elif nb['NotebookInstanceStatus'] == 'InService':
                    instance_type = nb['InstanceType']
                    monthly_cost = self._estimate_sagemaker_cost(instance_type)
                    self.results['underutilized'].append({
                        'resource_type': 'SageMaker Notebook (Running)',
                        'resource_id': nb['NotebookInstanceName'],
                        'region': region,
                        'instance_type': instance_type,
                        'monthly_cost': f"${monthly_cost:.2f}",
                        'action': '⚠️ REVIEW - Consider stopping when not in use'
                    })
            
            # Check endpoints (inference)
            endpoints = sagemaker.list_endpoints()
            for ep in endpoints['Endpoints']:
                ep_details = sagemaker.describe_endpoint(EndpointName=ep['EndpointName'])
                
                # Get invocation metrics
                cloudwatch = boto3.client('cloudwatch', region_name=region)
                invocations = cloudwatch.get_metric_statistics(
                    Namespace='AWS/SageMaker',
                    MetricName='ModelInvocations',
                    Dimensions=[{'Name': 'EndpointName', 'Value': ep['EndpointName']}],
                    StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                    EndTime=datetime.now(timezone.utc),
                    Period=86400,
                    Statistics=['Sum']
                )
                
                total_invocations = sum(dp['Sum'] for dp in invocations['Datapoints']) if invocations['Datapoints'] else 0
                
                if total_invocations == 0:
                    self.results['stop_immediately'].append({
                        'resource_type': 'SageMaker Endpoint',
                        'resource_id': ep['EndpointName'],
                        'region': region,
                        'invocations_7d': 0,
                        'action': '🛑 DELETE - No invocations, expensive idle resource',
                        'note': 'Endpoints are expensive even when idle'
                    })
        except Exception as e:
            print(f"Error analyzing SageMaker in {region}: {str(e)}")
    
    def analyze_efs(self, region):
        """Analyze EFS file systems"""
        
        efs = boto3.client('efs', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name=region)
        
        try:
            file_systems = efs.describe_file_systems()
            
            for fs in file_systems['FileSystems']:
                fs_id = fs['FileSystemId']
                size_bytes = fs['SizeInBytes']['Value']
                size_gb = size_bytes / (1024**3)
                
                # Get connection count
                connections = cloudwatch.get_metric_statistics(
                    Namespace='AWS/EFS',
                    MetricName='ClientConnections',
                    Dimensions=[{'Name': 'FileSystemId', 'Value': fs_id}],
                    StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                    EndTime=datetime.now(timezone.utc),
                    Period=3600,
                    Statistics=['Sum']
                )
                
                total_connections = sum(dp['Sum'] for dp in connections['Datapoints']) if connections['Datapoints'] else 0
                monthly_cost = size_gb * 0.30  # $0.30/GB-month for standard
                
                if total_connections == 0 and size_gb > 0.1:
                    self.results['stop_immediately'].append({
                        'resource_type': 'EFS File System',
                        'resource_id': fs_id,
                        'region': region,
                        'size': f"{size_gb:.2f} GB",
                        'connections_7d': 0,
                        'monthly_cost': f"${monthly_cost:.2f}",
                        'action': '🛑 DELETE - No connections in last 7 days',
                        'potential_savings': f"${monthly_cost:.2f}/month"
                    })
                    self.results['total_potential_savings'] += monthly_cost
        except Exception as e:
            print(f"Error analyzing EFS in {region}: {str(e)}")
    
    def analyze_fsx(self, region):
        """Analyze FSx file systems"""
        
        fsx = boto3.client('fsx', region_name=region)
        
        try:
            file_systems = fsx.describe_file_systems()
            
            for fs in file_systems['FileSystems']:
                fs_id = fs['FileSystemId']
                fs_type = fs['FileSystemType']
                storage_capacity = fs['StorageCapacity']
                
                # FSx costs vary by type
                cost_per_gb = {'WINDOWS': 0.13, 'LUSTRE': 0.14, 'ONTAP': 0.16, 'OPENZFS': 0.20}
                monthly_cost = storage_capacity * cost_per_gb.get(fs_type, 0.15)
                
                self.results['underutilized'].append({
                    'resource_type': f'FSx {fs_type} File System',
                    'resource_id': fs_id,
                    'region': region,
                    'storage_capacity': f"{storage_capacity} GB",
                    'monthly_cost': f"${monthly_cost:.2f}",
                    'action': '⚠️ REVIEW - FSx is expensive, ensure it\'s actively used'
                })
        except Exception as e:
            print(f"Error analyzing FSx in {region}: {str(e)}")
    
    def analyze_dynamodb(self, region):
        """Analyze DynamoDB tables"""
        
        dynamodb = boto3.client('dynamodb', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name=region)
        
        try:
            tables = dynamodb.list_tables()
            
            for table_name in tables['TableNames']:
                table_info = dynamodb.describe_table(TableName=table_name)
                
                # Get read/write metrics
                reads = cloudwatch.get_metric_statistics(
                    Namespace='AWS/DynamoDB',
                    MetricName='ConsumedReadCapacityUnits',
                    Dimensions=[{'Name': 'TableName', 'Value': table_name}],
                    StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                    EndTime=datetime.now(timezone.utc),
                    Period=86400,
                    Statistics=['Sum']
                )
                
                total_reads = sum(dp['Sum'] for dp in reads['Datapoints']) if reads['Datapoints'] else 0
                
                if total_reads == 0:
                    self.results['cleanup_candidates'].append({
                        'resource_type': 'DynamoDB Table',
                        'resource_id': table_name,
                        'region': region,
                        'reads_7d': 0,
                        'action': '🗑️ REVIEW - No read activity in last 7 days'
                    })
        except Exception as e:
            print(f"Error analyzing DynamoDB in {region}: {str(e)}")
    
    def analyze_cloudfront(self, region):
        """Analyze CloudFront distributions (global service)"""
        if region != 'us-east-1':
            return
        
        
        cloudfront = boto3.client('cloudfront', region_name=region)
        cloudwatch = boto3.client('cloudwatch', region_name='us-east-1')
        
        try:
            distributions = cloudfront.list_distributions()
            
            if 'DistributionList' in distributions and 'Items' in distributions['DistributionList']:
                for dist in distributions['DistributionList']['Items']:
                    dist_id = dist['Id']
                    
                    # Get request count
                    requests = cloudwatch.get_metric_statistics(
                        Namespace='AWS/CloudFront',
                        MetricName='Requests',
                        Dimensions=[{'Name': 'DistributionId', 'Value': dist_id}],
                        StartTime=datetime.now(timezone.utc) - timedelta(days=self.days_lookback),
                        EndTime=datetime.now(timezone.utc),
                        Period=86400,
                        Statistics=['Sum']
                    )
                    
                    total_requests = sum(dp['Sum'] for dp in requests['Datapoints']) if requests['Datapoints'] else 0
                    
                    if total_requests < 100 and dist['Enabled']:
                        self.results['underutilized'].append({
                            'resource_type': 'CloudFront Distribution',
                            'resource_id': dist_id,
                            'domain': dist['DomainName'],
                            'region': 'global',
                            'requests_7d': int(total_requests),
                            'status': 'Enabled',
                            'action': '⚠️ REVIEW - Very low traffic, consider disabling'
                        })
        except Exception as e:
            print(f"Error analyzing CloudFront: {str(e)}")
    
    def analyze_elastic_beanstalk(self, region):
        """Analyze Elastic Beanstalk environments"""
        
        eb = boto3.client('elasticbeanstalk', region_name=region)
        
        try:
            apps = eb.describe_applications()
            
            for app in apps['Applications']:
                envs = eb.describe_environments(ApplicationName=app['ApplicationName'])
                
                for env in envs['Environments']:
                    if env['Status'] == 'Terminated':
                        continue
                    
                    if env['Health'] == 'Grey' or env['Status'] == 'Ready':
                        self.results['underutilized'].append({
                            'resource_type': 'Elastic Beanstalk Environment',
                            'resource_id': env['EnvironmentName'],
                            'application': app['ApplicationName'],
                            'region': region,
                            'health': env['Health'],
                            'status': env['Status'],
                            'action': '⚠️ REVIEW - Check if environment is actively used'
                        })
        except Exception as e:
            print(f"Error analyzing Elastic Beanstalk in {region}: {str(e)}")
    
    def _estimate_sagemaker_cost(self, instance_type):
        """Estimate SageMaker monthly cost"""
        costs = {
            'ml.t3.medium': 35.04, 'ml.t3.large': 70.08, 'ml.t3.xlarge': 140.16,
            'ml.m5.large': 83.95, 'ml.m5.xlarge': 167.90, 'ml.m5.2xlarge': 335.81,
        }
        return costs.get(instance_type, 150.0)
    
    def _estimate_ec2_cost(self, instance_type):
        """Estimate monthly EC2 cost (simplified)"""
        costs = {
            't2.micro': 8.35, 't2.small': 16.70, 't2.medium': 33.41, 't2.large': 66.82,
            't3.micro': 7.59, 't3.small': 15.18, 't3.medium': 30.37, 't3.large': 60.74,
            'm5.large': 69.35, 'm5.xlarge': 138.70, 'm5.2xlarge': 277.40,
            'c5.large': 61.63, 'c5.xlarge': 123.26, 'c5.2xlarge': 246.53,
            'r5.large': 90.40, 'r5.xlarge': 180.80, 'r5.2xlarge': 361.60,
        }
        return costs.get(instance_type, 100.0)  # Default estimate
    
    def _estimate_rds_cost(self, db_class, engine):
        """Estimate monthly RDS cost (simplified)"""
        costs = {
            'db.t3.micro': 14.00, 'db.t3.small': 28.00, 'db.t3.medium': 56.00,
            'db.t3.large': 112.00, 'db.t3.xlarge': 224.00,
            'db.m5.large': 138.00, 'db.m5.xlarge': 276.00, 'db.m5.2xlarge': 552.00,
            'db.r5.large': 180.00, 'db.r5.xlarge': 360.00,
        }
        return costs.get(db_class, 150.0)
    
    def _calculate_ebs_cost(self, volume):
        """Calculate EBS monthly cost"""
        size = volume['Size']
        vol_type = volume['VolumeType']
        
        costs_per_gb = {
            'gp2': 0.10, 'gp3': 0.08, 'io1': 0.125, 'io2': 0.125,
            'st1': 0.045, 'sc1': 0.025, 'standard': 0.05
        }
        
        return size * costs_per_gb.get(vol_type, 0.10)
    
    def _suggest_smaller_instance(self, current_type):
        """Suggest a smaller instance type"""
        downgrade_map = {
            't3.large': 't3.medium', 't3.xlarge': 't3.large', 't3.2xlarge': 't3.xlarge',
            'm5.large': 't3.large', 'm5.xlarge': 'm5.large', 'm5.2xlarge': 'm5.xlarge',
            'c5.large': 't3.medium', 'c5.xlarge': 'c5.large', 'c5.2xlarge': 'c5.xlarge',
            'r5.large': 'm5.large', 'r5.xlarge': 'r5.large', 'r5.2xlarge': 'r5.xlarge',
        }
        return downgrade_map.get(current_type, current_type.replace('xlarge', 'large'))
    
    def _suggest_smaller_rds(self, current_class):
        """Suggest a smaller RDS instance class"""
        downgrade_map = {
            'db.t3.medium': 'db.t3.small', 'db.t3.large': 'db.t3.medium',
            'db.t3.xlarge': 'db.t3.large', 'db.t3.2xlarge': 'db.t3.xlarge',
            'db.m5.large': 'db.t3.large', 'db.m5.xlarge': 'db.m5.large',
            'db.r5.large': 'db.m5.large', 'db.r5.xlarge': 'db.r5.large',
        }
        return downgrade_map.get(current_class, current_class.replace('xlarge', 'large'))
    
    def analyze_region(self, region):
        """Analyze all resources in a single region"""
        try:
            self.analyze_ec2_instances(region)
            self.analyze_rds_instances(region)
            self.analyze_documentdb(region)
            self.analyze_neptune(region)
            self.analyze_memorydb(region)
            self.analyze_ebs_volumes(region)
            self.analyze_elastic_ips(region)
            self.analyze_load_balancers(region)
            self.analyze_nat_gateways(region)
            self.analyze_lambda_functions(region)
            self.analyze_s3_buckets(region)
            self.analyze_elasticache(region)
            self.analyze_elasticsearch(region)
            self.analyze_ecs_clusters(region)
            self.analyze_redshift(region)
            self.analyze_sagemaker(region)
            self.analyze_efs(region)
            self.analyze_fsx(region)
            self.analyze_dynamodb(region)
            self.analyze_cloudfront(region)
            self.analyze_elastic_beanstalk(region)
        except Exception as e:
            pass  # Silently handle errors
    
    def run_analysis(self, regions=None):
        """Run analysis across all or specified regions"""
        if regions is None:
            regions = self.get_all_regions()
        
        import sys
        import time
        from threading import Lock
        
        services = [
            "EC2 Instances", "RDS Databases", "DocumentDB", "Neptune", "MemoryDB",
            "EBS Volumes", "Elastic IPs", "Load Balancers", "NAT Gateways",
            "Lambda Functions", "S3 Buckets", "ElastiCache", "Elasticsearch",
            "ECS Clusters", "Redshift", "SageMaker", "EFS", "FSx",
            "DynamoDB", "CloudFront", "Elastic Beanstalk"
        ]
        
        print(f"\n🔍 AWS Resource Usage Analysis")
        print(f"📅 Lookback: {self.days_lookback} days")
        print(f"🌍 Regions: {len(regions)} | 📦 Services: {len(services)}\n")
        print(f"{'─'*80}\n")
        
        # Show regions and services side by side
        max_rows = max(len(regions), len(services))
        print(f"{'REGIONS':<35} {'SERVICES':<45}")
        print(f"{'─'*34}  {'─'*44}")
        
        for i in range(max_rows):
            region = f" {i+1:2d}. {regions[i]}" if i < len(regions) else ""
            service = f" {i+1:2d}. {services[i]}" if i < len(services) else ""
            print(f"{region:<35} {service:<45}")
        
        print(f"\n{'─'*80}\n")
        
        # Track completion
        lock = Lock()
        
        def analyze_with_status(region):
            start = time.time()
            self.analyze_region(region)
            duration = int(time.time() - start)
            
            with lock:
                sys.stdout.write(f"  ● {region:<25} Completed in {duration}s\n")
                sys.stdout.flush()
        
        # Run parallel analysis
        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = [executor.submit(analyze_with_status, region) for region in regions]
            
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception:
                    pass
        
        print(f"\n{'─'*80}\n")
        self.generate_report()
    
    def generate_report(self):
        """Generate formatted report"""
        print("\n" + "="*80)
        print("AWS RESOURCE USAGE ANALYSIS REPORT")
        print(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        print("="*80)
        
        # Summary
        print(f"\n📊 SUMMARY")
        print(f"{'─'*80}")
        print(f"Stop Immediately:      {len(self.results['stop_immediately'])} resources")
        print(f"Downgrade Candidates:  {len(self.results['downgrade_candidates'])} resources")
        print(f"Underutilized:         {len(self.results['underutilized'])} resources")
        print(f"Cleanup Candidates:    {len(self.results['cleanup_candidates'])} resources")
        print(f"\n💰 TOTAL POTENTIAL MONTHLY SAVINGS: ${self.results['total_potential_savings']:.2f}")
        
        # Stop Immediately
        if self.results['stop_immediately']:
            print(f"\n\n🛑 STOP IMMEDIATELY ({len(self.results['stop_immediately'])} resources)")
            print(f"{'─'*80}")
            for item in self.results['stop_immediately']:
                print(f"\n{item['resource_type']}: {item['resource_id']}")
                print(f"  Region: {item['region']}")
                if 'name' in item:
                    print(f"  Name: {item['name']}")
                if 'avg_cpu' in item:
                    print(f"  CPU Usage: {item['avg_cpu']} avg, {item['max_cpu']} max")
                if 'avg_connections' in item:
                    print(f"  Connections: {item['avg_connections']} avg")
                if 'healthy_targets' in item:
                    print(f"  Healthy Targets: {item['healthy_targets']}")
                print(f"  💵 Cost: {item['monthly_cost']}")
                print(f"  ✅ {item['action']}")
                print(f"  💰 Savings: {item['potential_savings']}")
        
        # Downgrade Candidates
        if self.results['downgrade_candidates']:
            print(f"\n\n⬇️  DOWNGRADE CANDIDATES ({len(self.results['downgrade_candidates'])} resources)")
            print(f"{'─'*80}")
            for item in self.results['downgrade_candidates']:
                print(f"\n{item['resource_type']}: {item['resource_id']}")
                print(f"  Region: {item['region']}")
                if 'name' in item:
                    print(f"  Name: {item['name']}")
                if 'current_type' in item:
                    print(f"  Current: {item['current_type']}")
                if 'current_class' in item:
                    print(f"  Current: {item['current_class']}")
                if 'avg_cpu' in item:
                    print(f"  CPU Usage: {item['avg_cpu']} avg, {item['max_cpu']} max")
                print(f"  💵 Current Cost: {item['current_cost']}")
                print(f"  ✅ {item['action']}")
                print(f"  💰 Potential Savings: {item['potential_savings']}")
        
        # Underutilized
        if self.results['underutilized']:
            print(f"\n\n⚠️  UNDERUTILIZED RESOURCES ({len(self.results['underutilized'])} resources)")
            print(f"{'─'*80}")
            for item in self.results['underutilized']:
                print(f"\n{item['resource_type']}: {item['resource_id']}")
                print(f"  Region: {item['region']}")
                if 'name' in item:
                    print(f"  Name: {item['name']}")
                if 'avg_cpu' in item:
                    print(f"  CPU Usage: {item['avg_cpu']} avg, {item['max_cpu']} max")
                if 'monthly_cost' in item:
                    print(f"  💵 Cost: {item['monthly_cost']}")
                print(f"  ✅ {item['action']}")
                if 'recommendation' in item:
                    print(f"  📋 {item['recommendation']}")
        
        # Cleanup Candidates
        if self.results['cleanup_candidates']:
            print(f"\n\n🗑️  CLEANUP CANDIDATES ({len(self.results['cleanup_candidates'])} resources)")
            print(f"{'─'*80}")
            for item in self.results['cleanup_candidates']:
                print(f"\n{item['resource_type']}: {item['resource_id']}")
                print(f"  Region: {item['region']}")
                if 'size' in item:
                    print(f"  Size: {item['size']}")
                if 'type' in item and 'instance_type' not in item:
                    print(f"  Type: {item['type']}")
                if 'monthly_cost' in item:
                    print(f"  💵 Cost: {item['monthly_cost']}")
                print(f"  ✅ {item['action']}")
                if 'potential_savings' in item:
                    print(f"  💰 Potential Savings: {item['potential_savings']}")
        
        # Export JSON
        self._export_json_report()
    
    def _export_json_report(self):
        """Export results to JSON file"""
        output_file = f'aws_usage_report_{datetime.now().strftime("%Y%m%d_%H%M%S")}.json'
        
        export_data = {
            'generated_at': datetime.now().isoformat(),
            'analysis_period_days': self.days_lookback,
            'summary': {
                'stop_immediately_count': len(self.results['stop_immediately']),
                'downgrade_candidates_count': len(self.results['downgrade_candidates']),
                'underutilized_count': len(self.results['underutilized']),
                'cleanup_candidates_count': len(self.results['cleanup_candidates']),
                'total_potential_monthly_savings': round(self.results['total_potential_savings'], 2)
            },
            'results': self.results
        }
        
        with open(output_file, 'w') as f:
            json.dump(export_data, f, indent=2, default=str)
        
        print(f"\n\n📄 Detailed JSON report exported: {output_file}")


def main():
    parser = argparse.ArgumentParser(description='AWS Resource Usage Analyzer')
    parser.add_argument('--days', type=int, default=7, help='Days to look back for metrics (default: 7)')
    parser.add_argument('--regions', nargs='+', help='Specific regions to analyze (default: all)')
    
    args = parser.parse_args()
    
    analyzer = AWSUsageAnalyzer(days_lookback=args.days)
    analyzer.run_analysis(regions=args.regions)


if __name__ == '__main__':
    main()
