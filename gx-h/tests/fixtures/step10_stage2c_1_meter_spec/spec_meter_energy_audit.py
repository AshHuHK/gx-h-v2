"""Standalone 1A pure-AST specification for `org.gx.meter-energy-audit@1.0.0`."""

GX_METHOD_SPEC = {
    "package": {
        "id": "org.gx.meter-energy-audit",
        "version": "1.0.0",
        "api_version": "1.0",
        "kind": "tool_provider",
        "gx_compat": ">=3.0,<4.0",
        "dependencies": [
            {
                "id": "org.gx.meter-energy-verifier",
                "version": "1.0.0",
            },
        ],
        "labels": {
            "gx_capability_collections": "meter_energy",
        },
        "description": "Independent non-biology meter time-series ingestion and electrical energy conservation audit package.",
        "plugin_docstring": "Independent non-biology meter telemetry & energy conservation plugin.",
    },
    "methods": [
        {
            "capability_id": "meter-telemetry-ingest",
            "version": "1",
            "script": "scripts/ingest_telemetry.py",
            "args": ["{in.raw_telemetry}", "{out.dir}"],
            "outputs": [
                {
                    "name": "telemetry_series.json",
                    "kind": "file:json_report",
                    "required": True,
                    "nature": "observed",
                    "source_roles": ["raw_telemetry"],
                },
            ],
            "method_card": {
                "family": "meter_telemetry_ingestion",
                "mechanism": "deterministic time-series aggregation and monotonicity check",
                "objective": "normalize raw main-feeder and submeter interval readings into an auditable series summary",
                "estimator": "deterministic_sum",
                "training_data_lineage": "none (deterministic telemetry normalization)",
            },
            "contract": {},
            "limitations": "Deterministic interval aggregation; assumes kWh units and explicit null for missing meter channels.",
            "taxonomy": {
                "plugin_category": "small_module",
                "views": ["data_processing"],
                "resource_form": "data_processing",
                "implementation_mode": "deterministic_timeseries",
                "taxonomy_paths": [
                    {
                        "domain": "energy_systems",
                        "domain_zh": "能源系统",
                        "activity": "telemetry_ingestion",
                        "activity_zh": "电表时序归整",
                        "task": "meter_timeseries_normalization",
                        "task_zh": "电表时序清洗与汇总",
                    },
                ],
                "object_tags": ["meter_telemetry", "energy_timeseries", "电表时序", "电量"],
            },
        },
        {
            "capability_id": "meter-energy-balance",
            "version": "1",
            "script": "scripts/evaluate_balance.py",
            "args": ["{in.telemetry_series}", "{in.meter_spec}", "{out.dir}"],
            "outputs": [
                {
                    "name": "balance.json",
                    "kind": "file:json_report",
                    "required": True,
                    "nature": "analysis",
                    "source_roles": ["telemetry_series", "meter_spec"],
                },
            ],
            "method_card": {
                "family": "meter_energy_conservation",
                "mechanism": "deterministic feeder-to-submeter electrical energy conservation residual calculation",
                "objective": "audit whether submeter totals plus reported losses conserve main feeder kWh within meter tolerance",
                "estimator": "deterministic_balance",
                "training_data_lineage": "none (physical conservation law)",
            },
            "contract": {
                "verifier": {
                    "id": "org.gx.meter_energy.conservation_verifier/1",
                    "digest": "e8bbf80d0e9ab4782baca1f32a693d42dafc3c092e78f6010e93c8325bd6426d",
                },
            },
            "limitations": "Requires complete non-null main and submeter readings; sensor dropouts produce unassessable balance reports.",
            "taxonomy": {
                "plugin_category": "method_model",
                "views": ["evaluation"],
                "resource_form": "evaluation",
                "implementation_mode": "deterministic_conservation_audit",
                "taxonomy_paths": [
                    {
                        "domain": "energy_systems",
                        "domain_zh": "能源系统",
                        "activity": "conservation_audit",
                        "activity_zh": "电量守恒审计",
                        "task": "submeter_energy_balance_verification",
                        "task_zh": "主表与分表电量守恒核查",
                    },
                ],
                "object_tags": ["meter_telemetry", "energy_conservation", "电量守恒", "能源审计"],
            },
        },
    ],
}
