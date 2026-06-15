import time
import argparse
from dotenv import load_dotenv

from auth import aws_client
from vpc import (
    create_vpc,
    add_name_tag,
    get_or_set_igw,
    create_route_table_without_route,
    create_subnet,
    associate_route_table_to_subnet,
    create_route_table_with_route,
    enable_auto_public_ips,
)
from ec2 import (
    create_key_pair,
    create_security_group,
    add_ssh_access_sg,
    run_ec2,
)
from rds import (
    create_db_subnet_group,
    create_rds_security_group,
    create_db_instance,
)

load_dotenv()


def parse_args():
    parser = argparse.ArgumentParser(description="AWS Infra Provisioning Script")

    # VPC / Network
    parser.add_argument("--vpc-cidr", default="10.0.0.0/16")
    parser.add_argument("--az1", default="us-east-1a")
    parser.add_argument("--az2", default="us-east-1b")

    # Naming
    parser.add_argument("--vpc-name", default="vpc_name")
    parser.add_argument("--private-subnet-1", default="private_subnet_name_1")
    parser.add_argument("--private-subnet-2", default="private_subnet_name_2")
    parser.add_argument("--public-subnet", default="public_subnet_name_1")
    parser.add_argument("--route-table-name", default="my_route_name")
    parser.add_argument("--key-name", default="key_name")
    parser.add_argument("--ec2-sg-name", default="ec2_name-sg")
    parser.add_argument("--ec2-name", default="ec2_name")
    parser.add_argument("--rds-sg-name", default="ec2_name_automated-sg-rds")

    # CIDRs
    parser.add_argument("--private-cidr-1", default="10.0.0.0/24")
    parser.add_argument("--private-cidr-2", default="10.0.1.0/24")
    parser.add_argument("--public-cidr", default="10.0.2.0/24")

    # Toggles
    parser.add_argument("--skip-ec2", action="store_true")
    parser.add_argument("--skip-rds", action="store_true")

    # Rollback
    parser.add_argument(
        "--rollback",
        action="store_true",
        help="Automatically rollback all created resources on failure (no interactive prompt)",
    )

    return parser.parse_args()


# ──────────────────────────────────────────────
# Rollback
# ──────────────────────────────────────────────

def rollback(ec2_client, rds_client, created):
    """
    Delete every resource recorded in `created`, in reverse (safe) order.
    Each step is wrapped in try/except so one failure never blocks the rest.
    """
    print("\n⚠️  Starting rollback — deleting all created resources...\n")

    # 1. RDS instance  (must go before subnet group / sg)
    if created.get("db_instance"):
        try:
            print(f"  Deleting RDS instance: {created['db_instance']}")
            rds_client.delete_db_instance(
                DBInstanceIdentifier=created["db_instance"],
                SkipFinalSnapshot=True,
                DeleteAutomatedBackups=True,
            )
            print("  ⏳ Waiting for RDS instance to be deleted...")
            waiter = rds_client.get_waiter("db_instance_deleted")
            waiter.wait(DBInstanceIdentifier=created["db_instance"])
            print("  ✅ RDS instance deleted.")
        except Exception as e:
            print(f"  ❌ Failed to delete RDS instance: {e}")

    # 2. RDS subnet group
    if created.get("rds_subnet_group"):
        try:
            print(f"  Deleting RDS subnet group: {created['rds_subnet_group']}")
            rds_client.delete_db_subnet_group(DBSubnetGroupName=created["rds_subnet_group"])
            print("  ✅ RDS subnet group deleted.")
        except Exception as e:
            print(f"  ❌ Failed to delete RDS subnet group: {e}")

    # 3. RDS security group
    if created.get("rds_sg_id"):
        try:
            print(f"  Deleting RDS security group: {created['rds_sg_id']}")
            ec2_client.delete_security_group(GroupId=created["rds_sg_id"])
            print("  ✅ RDS security group deleted.")
        except Exception as e:
            print(f"  ❌ Failed to delete RDS security group: {e}")

    # 4. EC2 instance  (must terminate before deleting its SG)
    if created.get("ec2_instance_id"):
        try:
            print(f"  Terminating EC2 instance: {created['ec2_instance_id']}")
            ec2_client.terminate_instances(InstanceIds=[created["ec2_instance_id"]])
            print("  ⏳ Waiting for EC2 instance to terminate...")
            waiter = ec2_client.get_waiter("instance_terminated")
            waiter.wait(InstanceIds=[created["ec2_instance_id"]])
            print("  ✅ EC2 instance terminated.")
        except Exception as e:
            print(f"  ❌ Failed to terminate EC2 instance: {e}")

    # 5. EC2 security group
    if created.get("ec2_sg_id"):
        try:
            print(f"  Deleting EC2 security group: {created['ec2_sg_id']}")
            ec2_client.delete_security_group(GroupId=created["ec2_sg_id"])
            print("  ✅ EC2 security group deleted.")
        except Exception as e:
            print(f"  ❌ Failed to delete EC2 security group: {e}")

    # 6. Key pair
    if created.get("key_name"):
        try:
            print(f"  Deleting key pair: {created['key_name']}")
            ec2_client.delete_key_pair(KeyName=created["key_name"])
            print("  ✅ Key pair deleted.")
        except Exception as e:
            print(f"  ❌ Failed to delete key pair: {e}")

    # 7. Route tables (disassociate first, then delete)
    for rtb_id in reversed(created.get("route_tables", [])):
        try:
            print(f"  Deleting route table: {rtb_id}")
            associations = ec2_client.describe_route_tables(
                RouteTableIds=[rtb_id]
            )["RouteTables"][0].get("Associations", [])
            for assoc in associations:
                if not assoc.get("Main"):
                    ec2_client.disassociate_route_table(
                        AssociationId=assoc["RouteTableAssociationId"]
                    )
            ec2_client.delete_route_table(RouteTableId=rtb_id)
            print(f"  ✅ Route table {rtb_id} deleted.")
        except Exception as e:
            print(f"  ❌ Failed to delete route table {rtb_id}: {e}")

    # 8. Subnets
    for subnet_id in reversed(created.get("subnets", [])):
        try:
            print(f"  Deleting subnet: {subnet_id}")
            ec2_client.delete_subnet(SubnetId=subnet_id)
            print(f"  ✅ Subnet {subnet_id} deleted.")
        except Exception as e:
            print(f"  ❌ Failed to delete subnet {subnet_id}: {e}")

    # 9. Internet gateway (detach first, then delete)
    if created.get("igw_id") and created.get("vpc_id"):
        try:
            print(f"  Detaching and deleting IGW: {created['igw_id']}")
            ec2_client.detach_internet_gateway(
                InternetGatewayId=created["igw_id"],
                VpcId=created["vpc_id"],
            )
            ec2_client.delete_internet_gateway(InternetGatewayId=created["igw_id"])
            print("  ✅ IGW deleted.")
        except Exception as e:
            print(f"  ❌ Failed to delete IGW: {e}")

    # 10. VPC (must be last)
    if created.get("vpc_id"):
        try:
            print(f"  Deleting VPC: {created['vpc_id']}")
            ec2_client.delete_vpc(VpcId=created["vpc_id"])
            print("  ✅ VPC deleted.")
        except Exception as e:
            print(f"  ❌ Failed to delete VPC: {e}")

    print("\n✅ Rollback complete.\n")


def _confirm_rollback():
    """Ask interactively whether to roll back when --rollback flag is not set."""
    try:
        answer = input("\n❓ Do you want to rollback all created resources? [y/N]: ").strip().lower()
        return answer == "y"
    except (EOFError, KeyboardInterrupt):
        return False


# ──────────────────────────────────────────────
# Setup helpers  (each records what it creates)
# ──────────────────────────────────────────────

def setup_vpc(ec2_client, args, created):
    vpc_id = create_vpc(ec2_client, args.vpc_cidr)
    created["vpc_id"] = vpc_id
    add_name_tag(ec2_client, vpc_id, args.vpc_name)

    igw_id = get_or_set_igw(ec2_client, vpc_id)
    created["igw_id"] = igw_id

    return vpc_id


def setup_private_subnets(ec2_client, vpc_id, args, created):
    private_subnets = []

    subnet_id_1 = create_subnet(ec2_client, vpc_id, args.private_cidr_1, args.private_subnet_1, args.az1)
    created.setdefault("subnets", []).append(subnet_id_1)
    rtb_id_1 = create_route_table_without_route(ec2_client, vpc_id)
    created.setdefault("route_tables", []).append(rtb_id_1)
    associate_route_table_to_subnet(ec2_client, rtb_id_1, subnet_id_1)
    private_subnets.append(subnet_id_1)

    subnet_id_2 = create_subnet(ec2_client, vpc_id, args.private_cidr_2, args.private_subnet_2, args.az2)
    created.setdefault("subnets", []).append(subnet_id_2)
    rtb_id_2 = create_route_table_without_route(ec2_client, vpc_id)
    created.setdefault("route_tables", []).append(rtb_id_2)
    time.sleep(5)
    associate_route_table_to_subnet(ec2_client, rtb_id_2, subnet_id_2)
    private_subnets.append(subnet_id_2)

    print(f"Private subnets: {private_subnets}")
    return private_subnets


def setup_public_subnet(ec2_client, vpc_id, args, created):
    subnet_id = create_subnet(ec2_client, vpc_id, args.public_cidr, args.public_subnet, args.az1)
    created.setdefault("subnets", []).append(subnet_id)

    igw_id = get_or_set_igw(ec2_client, vpc_id)
    rtb_id = create_route_table_with_route(ec2_client, vpc_id, args.route_table_name, igw_id)
    created.setdefault("route_tables", []).append(rtb_id)

    time.sleep(5)
    associate_route_table_to_subnet(ec2_client, rtb_id, subnet_id)
    enable_auto_public_ips(ec2_client, subnet_id, "enable")
    return subnet_id


def setup_ec2(ec2_client, vpc_id, public_subnet_id, args, created):
    create_key_pair(ec2_client, args.key_name)
    created["key_name"] = args.key_name

    ec2_sg_id = create_security_group(
        ec2_client,
        args.ec2_sg_name,
        "Security group to enable access on ec2",
        vpc_id,
    )
    created["ec2_sg_id"] = ec2_sg_id
    add_ssh_access_sg(ec2_client, ec2_sg_id)

    instance = run_ec2(ec2_client, ec2_sg_id, public_subnet_id, args.ec2_name, args.key_name)
    # Store instance id if run_ec2 returns it
    if isinstance(instance, str):
        created["ec2_instance_id"] = instance
    elif isinstance(instance, dict):
        created["ec2_instance_id"] = instance.get("InstanceId")

    return ec2_sg_id


def setup_rds(ec2_client, vpc_id, private_subnets, ec2_sg_id, args, created):
    rds_client = aws_client("rds")

    rds_subnet_group = create_db_subnet_group(rds_client, args.rds_sg_name, vpc_id, private_subnets)
    created["rds_subnet_group"] = rds_subnet_group

    rds_sg_id = create_rds_security_group(ec2_client, args.rds_sg_name, vpc_id, ec2_sg_id)
    created["rds_sg_id"] = rds_sg_id

    db = create_db_instance(rds_client, rds_sg_id, rds_subnet_group)
    if isinstance(db, str):
        created["db_instance"] = db
    elif isinstance(db, dict):
        created["db_instance"] = db.get("DBInstanceIdentifier")

    return rds_client


# ──────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────

def main():
    args = parse_args()
    ec2_client = aws_client("ec2")
    rds_client = aws_client("rds")

    # Tracks every resource created so rollback knows what to clean up
    created = {}

    try:
        vpc_id = setup_vpc(ec2_client, args, created)
        private_subnets = setup_private_subnets(ec2_client, vpc_id, args, created)
        public_subnet_id = setup_public_subnet(ec2_client, vpc_id, args, created)

        ec2_sg_id = None
        if not args.skip_ec2:
            ec2_sg_id = setup_ec2(ec2_client, vpc_id, public_subnet_id, args, created)

        if not args.skip_rds:
            rds_client = setup_rds(ec2_client, vpc_id, private_subnets, ec2_sg_id, args, created)

        print("\n✅ Infrastructure provisioned successfully.\n")

    except Exception as e:
        print(f"\n❌ Error during provisioning: {e}")

        should_rollback = args.rollback or _confirm_rollback()
        if should_rollback:
            rollback(ec2_client, rds_client, created)
        else:
            print("⚠️  Rollback skipped. Partially created resources may remain.")
        raise


if __name__ == "__main__":
    main()