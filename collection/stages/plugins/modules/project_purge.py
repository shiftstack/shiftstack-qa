#!/usr/bin/python

from ansible_collections.openstack.cloud.plugins.module_utils.openstack import OpenStackModule
from openstack import exceptions as openstack_exceptions

DOCUMENTATION = '''
---
module: project_purge
short_description: Purge all resources in an OpenStack project
version_added: "1.0.0"
author: "Itay Matza"
description:
  - Purge all resources in a specified OpenStack project.
  - Includes Nova server groups, Manila shares/snapshots, and Octavia
    load balancers (cascade delete) so ShiftStack cleanup / Pipeline B
    deploy-ocp-guest does not leave those leftovers behind.
options:
  cloud:
    description:
      - Cloud configuration to use.
    required: true
    type: str
  project:
    description:
      - Name of the project to purge resources from.
    required: true
    type: str
  keep_project:
    description:
      - Whether to keep the project after purging resources.
    default: false
    type: bool
  remove_external_networks:
    description:
      - Whether to remove external networks as part of the network purge.
    default: false
    type: bool
'''

EXAMPLES = '''
# Purge all resources in a project and delete the project
- name: Purge OpenStack project
  project_purge:
    cloud: mycloud
    project: myproject

# Purge all resources but keep the project
- name: Purge OpenStack project resources
  project_purge:
    cloud: mycloud
    project: myproject
    keep_project: true

# Purge all resources and remove external networks
- name: Purge OpenStack project and remove external networks
  project_purge:
    cloud: mycloud
    project: myproject
    remove_external_networks: true
'''

RETURN = '''
changed:
  description: Whether any changes were made.
  type: bool
  returned: Always
messages:
  description: A list of logs and messages.
  type: list
  returned: Always
'''


def _shared_file_system(conn):
    """Return the Manila proxy (SDK naming differs across versions)."""
    if hasattr(conn, 'shared_file_system'):
        return conn.shared_file_system
    if hasattr(conn, 'share'):
        return conn.share
    return None


def _list_load_balancers(conn, filters):
    if not hasattr(conn, 'load_balancer'):
        return []
    return conn.load_balancer.load_balancers(**filters)


def _delete_load_balancer(conn, resource_id):
    # Cascade removes listeners/pools/members/healthmonitors in one call.
    conn.load_balancer.delete_load_balancer(
        resource_id, cascade=True, ignore_missing=True)


def _list_share_snapshots(conn, filters):
    sfs = _shared_file_system(conn)
    if sfs is None:
        return []
    if hasattr(sfs, 'share_snapshots'):
        return sfs.share_snapshots(**filters)
    if hasattr(sfs, 'snapshots'):
        return sfs.snapshots(**filters)
    return []


def _delete_share_snapshot(conn, resource_id):
    sfs = _shared_file_system(conn)
    if sfs is None:
        return
    if hasattr(sfs, 'delete_share_snapshot'):
        sfs.delete_share_snapshot(resource_id, ignore_missing=True)
    elif hasattr(sfs, 'delete_snapshot'):
        sfs.delete_snapshot(resource_id, ignore_missing=True)


def _list_shares(conn, filters):
    sfs = _shared_file_system(conn)
    if sfs is None:
        return []
    return sfs.shares(**filters)


def _delete_share(conn, resource_id):
    sfs = _shared_file_system(conn)
    if sfs is None:
        return
    sfs.delete_share(resource_id, ignore_missing=True)


def _list_server_groups(conn, filters):
    # Nova server-group list often ignores project_id; filter below.
    return conn.compute.server_groups()


def _delete_server_group(conn, resource_id):
    conn.compute.delete_server_group(resource_id, ignore_missing=True)


# Insertion order matters: Octavia/Manila before network/compute dependents;
# server_group after servers so members are gone first.
RESOURCE_HANDLERS = {
    'load_balancer': {
        'list': _list_load_balancers,
        'delete': _delete_load_balancer,
    },
    'share_snapshot': {
        'list': _list_share_snapshots,
        'delete': _delete_share_snapshot,
    },
    'share': {
        'list': _list_shares,
        'delete': _delete_share,
    },
    'floating_ip': {
        'list': lambda conn, filters: conn.network.ips(details=True, **filters),
        'delete': lambda conn, resource_id: conn.network.delete_ip(resource_id)
    },
    'router': {
        'list': lambda conn, filters: conn.network.routers(details=True, **filters),
        'delete': lambda conn, resource_id: conn.network.delete_router(resource_id)
    },
    'snapshot': {
        'list': lambda conn, filters: conn.block_storage.snapshots(details=True, **filters),
        'delete': lambda conn, resource_id: conn.block_storage.delete_snapshot(resource_id)
    },
    'volume': {
        'list': lambda conn, filters: conn.block_storage.volumes(details=True, **filters),
        'delete': lambda conn, resource_id: conn.block_storage.delete_volume(resource_id)
    },
    'server': {
        'list': lambda conn, filters: conn.compute.servers(details=True, **filters),
        'delete': lambda conn, resource_id: conn.compute.delete_server(resource_id)
    },
    'server_group': {
        'list': _list_server_groups,
        'delete': _delete_server_group,
    },
    'port': {
        'list': lambda conn, filters: conn.network.ports(details=True, **filters),
        'delete': lambda conn, resource_id: conn.network.delete_port(resource_id)
    },
    'subnet': {
        'list': lambda conn, filters: conn.network.subnets(details=True, **filters),
        'delete': lambda conn, resource_id: conn.network.delete_subnet(resource_id)
    },
    'network': {
        'list': lambda conn, filters: conn.network.networks(details=True, **filters),
        'delete': lambda conn, resource_id: conn.network.delete_network(resource_id)
    },
    'image': {
        'list': lambda conn, filters: conn.image.images(details=True, **filters),
        'delete': lambda conn, resource_id: conn.image.delete_image(resource_id)
    },
    'security_group': {
        'list': lambda conn, filters: conn.network.security_groups(details=True, **filters),
        'delete': lambda conn, resource_id: conn.network.delete_security_group(resource_id)
    },
    'swift_container': {
        'list': lambda conn, filters: conn.object_store.containers(details=True, **filters),
        'delete': lambda conn, resource_id: conn.object_store.delete_container(resource_id)
    },
    # Commented out the flavor cleanup as we are creating them as public and they don't
    # belong to any project.
    # 'flavor': {
    #     'list': lambda conn, filters: conn.compute.flavors(**filters),
    #     'delete': lambda conn, resource_id: conn.compute.delete_flavor(resource_id)
    # },
}


class ProjectPurge(OpenStackModule):
    argument_spec = dict(
        project=dict(required=True),
        keep_project=dict(type='bool', default=False),
        remove_external_networks=dict(type='bool', default=False)
    )

    def run(self):
        """
        Main execution method called by Ansible.

        This method performs the purge operation on the specified OpenStack project,
        deleting all resources and optionally deleting the project itself.
        """
        project = self.params['project']
        keep_project = self.params['keep_project']
        remove_external_networks = self.params['remove_external_networks']
        self.results = dict(
            changed=False,
            messages=[]
        )

        try:
            project_obj = self.conn.identity.find_project(project,
                                                          ignore_missing=False)
            project_id = project_obj.id

            for resource, handler in RESOURCE_HANDLERS.items():
                resource_info = self.gather_resource_info(resource,
                                                          project_id,
                                                          remove_external_networks)
                if resource_info:
                    for res in resource_info:
                        self.log(f"Deleting {resource} with ID: {res.id}")
                        self.delete_resource(resource, res)

            if not keep_project:
                try:
                    self.conn.identity.delete_project(project_id)
                    self.log(f"Project {project} deleted successfully")
                except openstack_exceptions.ConflictException as e:
                    self.fail(msg=f"Failed to delete project {project}: {str(e)},",
                              **self.results)

            self.results['changed'] = True
            self.exit(
                msg=f"Project {project} purged successfully", **self.results)

        except Exception as e:
            self.fail(
                msg=f"Failed to purge project {project}: {str(e)}", **self.results)

    def _project_owned(self, res, project_id):
        owner = getattr(res, 'project_id', None)
        if owner is None:
            owner = getattr(res, 'tenant_id', None)
        if owner is None:
            owner = getattr(res, 'owner', None)
        return owner == project_id

    def gather_resource_info(self, resource, project_id, include_external_networks):
        """
        Gather information about resources to be purged.

        Args:
            resource (str): Type of resource to gather information for.
            project_id (str): ID of the OpenStack project.
            include_external_networks (bool): Whether to include external networks.

        Returns:
            list: List of resources to be purged.

        Raises:
            Exception: If the specified resource type is not supported.
        """
        handler = RESOURCE_HANDLERS.get(resource)
        if not handler:
            raise Exception(f"Unsupported resource type: {resource}")

        list_method = handler['list']
        filters = {'project_id': project_id}

        try:
            # Handle specific logic for server resource
            if resource == 'server':
                filters = {'all_projects': True}
                servers = list(list_method(self.conn, filters=filters))
                return [server for server in servers if server.project_id == project_id]

            # Handle logic for network resource
            if resource == 'network' and not include_external_networks:
                filters['router:external'] = False

            # Call the list method with the appropriate filters
            resources = list(list_method(self.conn, filters=filters))

            # Additional filtering for resources without reliable project filters
            if resource in ['image', 'swift_container', 'server_group',
                            'load_balancer', 'share', 'share_snapshot']:
                resources = [
                    res for res in resources
                    if self._project_owned(res, project_id)
                ]

            return resources
        except Exception as e:
            # Optional services (Manila/Octavia) or empty catalogs must not
            # abort the rest of the purge.
            self.log(
                f"Skipping {resource} purge (list failed): {e}")
            return []

    def _delete_share_access_rules(self, share):
        sfs = _shared_file_system(self.conn)
        if sfs is None:
            return
        rules = []
        try:
            if hasattr(sfs, 'access_rules'):
                rules = list(sfs.access_rules(share_id=share.id))
            elif hasattr(sfs, 'share_access_rules'):
                rules = list(sfs.share_access_rules(share_id=share.id))
        except Exception as e:
            self.log(
                f"Could not list access rules for share {share.id}: {e}")
            return

        for rule in rules:
            rule_id = getattr(rule, 'id', rule)
            try:
                if hasattr(sfs, 'delete_access_rule'):
                    sfs.delete_access_rule(rule_id, ignore_missing=True)
                elif hasattr(sfs, 'delete_share_access_rule'):
                    sfs.delete_share_access_rule(rule_id, ignore_missing=True)
                self.log(
                    f"Deleted access rule {rule_id} for share {share.id}")
            except Exception as e:
                self.log(
                    f"Failed to delete access rule {rule_id} for share "
                    f"{share.id}: {e}")

    def delete_resource(self, resource, res):
        """
        Delete a specific resource.

        Args:
            resource (str): Type of resource to delete.
            res (object): Resource object to delete.

        Raises:
            Exception: If the specified resource type is not supported.
        """
        handler = RESOURCE_HANDLERS.get(resource)
        if not handler:
            raise Exception(f"Unsupported resource type: {resource}")

        delete_method = handler['delete']
        try:
            if resource == 'port':
                if res.device_owner == 'network:router_interface':
                    self.conn.network.remove_interface_from_router(
                        res.device_id, port_id=res.id)
                    self.log(
                        f"Detached port {res.id} from router {res.device_id}")
                elif res.device_owner == 'network:router_gateway':
                    self.conn.network.update_router(
                        res.device_id, external_gateway_info=None)
                elif res.device_owner == 'network:floatingip':
                    floating_ip = self.conn.network.find_ip(
                        res.fixed_ips[0]['ip_address'])
                    self.conn.network.update_ip(floating_ip.id, port_id=None)
            elif resource == 'router':
                router_ifs_internal = self.conn.list_router_interfaces(res, 'internal')
                for port in router_ifs_internal:
                    self.log(f"Detaching interface {port.id} from router {res.id}")
                    try:
                        self.conn.network.remove_interface_from_router(
                            res.id, port_id=port.id)
                        self.log(f"Detached interface {port.id} from router {res.id}")
                    except Exception as e:
                        self.log(
                            f"Failed to detach interface {port.id} from router {res.id}: {str(e)}")
            elif resource == 'share':
                self._delete_share_access_rules(res)

            delete_method(self.conn, res.id)
            self.log(f"{resource} with ID: {res.id} deleted successfully".capitalize())
        except Exception as e:
            # Best-effort for optional services left behind by guest tests;
            # keep hard failures for core Nova/Neutron/Cinder/Glance resources.
            if resource in (
                'load_balancer', 'share', 'share_snapshot', 'server_group'
            ):
                self.log(
                    f"Failed to delete {resource} {res.id}: {e}")
                return
            raise


if __name__ == '__main__':
    module = ProjectPurge()
    module()
