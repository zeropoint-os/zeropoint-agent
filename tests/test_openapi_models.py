"""OpenAPI graph models are exhaustive and registry-derived."""

from __future__ import annotations

import unittest

from zeropoint_agent.handlers import NODE_REGISTRY
from zeropoint_agent.server import create_app


class OpenAPIGraphModelTests(unittest.TestCase):
    def setUp(self):
        self.schema = create_app().openapi()
        self.components = self.schema["components"]["schemas"]

    def test_graph_response_union_covers_every_registered_node_class(self):
        node_items = self.components["GraphResponse"]["properties"]["nodes"][
            "items"
        ]
        self.assertEqual(
            set(node_items["discriminator"]["mapping"]),
            {node_class.__name__ for node_class in NODE_REGISTRY.values()},
        )

    def test_create_union_covers_every_registered_short_type(self):
        request = self.schema["paths"]["/api/graph/nodes"]["post"]
        body = request["requestBody"]["content"]["application/json"]["schema"]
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
            "/api/node-types": "NodeTypesResponse",
            "/api/node-types/{type_name}": "NodeTypeSchema",
            "/api/meta": "AgentMetaResponse",
        }
        for path, model in expected.items():
            response = self.schema["paths"][path]["get"]["responses"]["200"]
            schema = response["content"]["application/json"]["schema"]
            self.assertEqual(schema["$ref"], f"#/components/schemas/{model}")

    def test_public_graph_operations_do_not_expose_parallel_runs_api(self):
        self.assertFalse(any(
            path.startswith("/api/runs") for path in self.schema["paths"]
        ))
        self.assertIn(
            "/api/graph/operations/{operation_id}",
            self.schema["paths"],
        )
        resolve = self.schema["paths"]["/api/graph/resolve"]["post"]
        resolve_schema = resolve["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        self.assertEqual(
            resolve_schema["$ref"],
            "#/components/schemas/ResolveResponse",
        )
        remove = self.schema["paths"]["/api/graph/{pattern}"]["delete"]
        remove_schema = remove["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        self.assertEqual(
            remove_schema["$ref"],
            "#/components/schemas/RemoveNodesResponse",
        )


if __name__ == "__main__":
    unittest.main()
