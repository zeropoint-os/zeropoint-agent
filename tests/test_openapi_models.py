"""OpenAPI graph models are exhaustive and registry-derived."""

from __future__ import annotations

import unittest

from zeropoint_agent.handlers import NODE_REGISTRY
from zeropoint_agent.nodes.hw.inventory import HardwareInventory
from zeropoint_agent.server import create_app


class OpenAPIGraphModelTests(unittest.TestCase):
    def setUp(self):
        self.schema = create_app().openapi()
        self.components = self.schema["components"]["schemas"]

    def test_graph_response_union_covers_every_registered_node_class(self):
        node_items = self.components["GraphResponse"]["properties"]["nodes"][
            "items"
        ]
        if "$ref" in node_items:
            node_items = self.components[node_items["$ref"].rsplit("/", 1)[-1]]
        self.assertEqual(
            set(node_items["discriminator"]["mapping"]),
            {node_class.__name__ for node_class in NODE_REGISTRY.values()},
        )

    def test_create_union_covers_every_registered_short_type(self):
        request = self.schema["paths"]["/api/graph/nodes"]["post"]
        body = request["requestBody"]["content"]["application/json"]["schema"]
        if "$ref" in body:
            body = self.components[body["$ref"].rsplit("/", 1)[-1]]
        if "$ref" in body:
            body = self.components[body["$ref"].rsplit("/", 1)[-1]]
        self.assertEqual(
            set(body["discriminator"]["mapping"]),
            set(NODE_REGISTRY),
        )
        for short_name, reference in body["discriminator"]["mapping"].items():
            component = self.components[reference.rsplit("/", 1)[-1]]
            self.assertIn("type", component["required"], short_name)
            self.assertEqual(
                component["properties"]["type"]["const"],
                short_name,
            )

    def test_hardware_inventory_api_uses_concrete_root_types(self):
        inventory_types = {
            name: node_type
            for name, node_type in NODE_REGISTRY.items()
            if issubclass(node_type, HardwareInventory)
        }
        self.assertEqual(
            set(inventory_types),
            {
                "disk_inventory",
                "gpu_inventory",
                "network_inventory",
                "pci_inventory",
                "system_inventory",
                "usb_inventory",
            },
        )
        self.assertNotIn("hardware_inventory", NODE_REGISTRY)
        self.assertNotIn("disks", NODE_REGISTRY)

    def test_default_property_metadata_is_overrideable_and_registry_derived(self):
        self.assertEqual(NODE_REGISTRY["module"].default_property, "children")
        self.assertEqual(NODE_REGISTRY["disk"].default_property, "children")
        for node_type in (
            "disk_inventory",
            "gpu_inventory",
            "network_inventory",
            "pci_inventory",
            "system_inventory",
            "usb_inventory",
        ):
            self.assertEqual(NODE_REGISTRY[node_type].default_property, "children")

        namespace_create = self.components["NamespaceCreateRequest"]
        namespace_update = self.components["NamespaceUpdateRequest"]
        self.assertIn("default_property", namespace_create["properties"])
        self.assertIn("default_property", namespace_update["properties"])

    def test_friendly_name_metadata_is_type_level_and_optional(self):
        self.assertEqual(NODE_REGISTRY["disk"].friendly_name_property, "name")
        self.assertEqual(NODE_REGISTRY["module"].friendly_name_property, "name")
        self.assertEqual(
            NODE_REGISTRY["partition"].friendly_name_property,
            "display_name",
        )
        self.assertEqual(
            NODE_REGISTRY["disk_inventory"].friendly_name_property,
            "display_name",
        )
        self.assertEqual(
            NODE_REGISTRY["hardware_device"].friendly_name_property,
            "name",
        )
        self.assertEqual(
            NODE_REGISTRY["intel_gpu"].friendly_name_property,
            "resolved_name",
        )
        self.assertIsNone(NODE_REGISTRY["namespace"].friendly_name_property)

        disk_resource = self.components["DiskResource"]["properties"]
        self.assertIn("friendly_name_property", disk_resource)
        self.assertIn("friendly_name", disk_resource)

        namespace_create = self.components["NamespaceCreateRequest"]
        namespace_update = self.components["NamespaceUpdateRequest"]
        self.assertNotIn("friendly_name", namespace_create["properties"])
        self.assertNotIn("friendly_name", namespace_update["properties"])

    def test_hardware_inventories_declare_descriptions(self):
        for node_type in (
            "disk_inventory",
            "gpu_inventory",
            "network_inventory",
            "pci_inventory",
            "system_inventory",
            "usb_inventory",
        ):
            inventory = NODE_REGISTRY[node_type]()
            self.assertTrue(inventory.description)

    def test_namespace_exposes_creatable_child_type_policy(self):
        namespace_config = self.components["NamespaceConfig"]["properties"]
        self.assertIn("creatable_child_types", namespace_config)
        var_create = self.components["VarCreateRequest"]["properties"]
        self.assertEqual(var_create["perms"]["default"], "rwd")

    def test_generic_subclasses_resolve_concrete_config_types(self):
        directory_value = self.components["DirectoryVarConfig"]["properties"][
            "value"
        ]
        self.assertIn({"type": "string"}, directory_value["anyOf"])
        link_target = self.components["LinkNodeConfig"]["properties"][
            "target_id"
        ]
        self.assertEqual(link_target["type"], "string")

    def test_generic_json_values_are_recursive_json_contracts(self):
        var_value = self.components["VarConfig"]["properties"]["value"]
        self.assertEqual(
            var_value["anyOf"][0]["$ref"],
            "#/components/schemas/JsonValue-Output",
        )
        terraform_outputs = self.components["TerraformResult"]["properties"][
            "outputs"
        ]
        self.assertEqual(
            terraform_outputs["additionalProperties"]["$ref"],
            "#/components/schemas/JsonValue-Output",
        )

    def test_webui_metadata_endpoints_have_explicit_response_models(self):
        expected = {
            "/api/health": "AgentHealthResponse",
            "/api/meta": "AgentMetaResponse",
        }
        for path, model in expected.items():
            response = self.schema["paths"][path]["get"]["responses"]["200"]
            schema = response["content"]["application/json"]["schema"]
            self.assertEqual(schema["$ref"], f"#/components/schemas/{model}")

    def test_public_graph_exposes_one_current_resolve(self):
        paths = self.schema["paths"]
        self.assertFalse(any(
            path.startswith((
                "/api/runs",
                "/api/jobs",
                "/api/promises",
                "/api/events",
                "/api/graph/operations",
            ))
            for path in paths
        ))
        for method, path in (
            ("post", "/api/graph/resolve"),
            ("get", "/api/graph/resolve"),
            ("post", "/api/graph/resolve/cancel"),
            ("post", "/api/graph/resolve/pause"),
            ("post", "/api/graph/resolve/resume"),
        ):
            success = "202" if method == "post" and path == "/api/graph/resolve" else "200"
            schema = paths[path][method]["responses"][success]["content"][
                "application/json"
            ]["schema"]
            self.assertEqual(
                schema["$ref"],
                "#/components/schemas/ResolveResponse",
            )
        remove = paths["/api/graph/nodes/{node_id}"]["delete"]
        remove_schema = remove["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        self.assertEqual(
            remove_schema["$ref"],
            "#/components/schemas/DeleteNodesResponse",
        )


if __name__ == "__main__":
    unittest.main()
