from typing import Any, Optional, Literal, List
from pathlib import Path
import json
import sqlite3

from energyplus_mcp_server.utils.path_utils import resolve_path
from energyplus_mcp_server.utils.results_summary import compare_summaries, sql_in_directory, summarize_sql


def _default_labels(paths: List[str]) -> List[str]:
    """Each run's folder name, or its file name when folders repeat."""
    names = [Path(p).parent.name or Path(p).stem for p in paths]
    if len(set(names)) == len(names):
        return names
    names = [Path(p).stem for p in paths]
    if len(set(names)) == len(names):
        return names
    return [f"run_{i + 1}" for i in range(len(paths))]


def register(mcp: Any, ep_manager: Any, config: Any) -> None:
    @mcp.tool()
    async def post_processing(
        action: Literal["parse_errors", "list_output_files", "query_sql_variables", "query_sql_timeseries", "query_sql_tabular", "visualize_output", "results_summary", "compare_runs", "capabilities"],
        output_directory: Optional[str] = None,
        err_file_path: Optional[str] = None,
        idf_name: Optional[str] = None,
        file_type: Literal["auto", "meter", "variable"] = "auto",
        custom_title: Optional[str] = None,
        sql_path: Optional[str] = None,
        frequency: Optional[str] = None,
        is_meter: Optional[bool] = None,
        name_filter: Optional[str] = None,
        include_summary: bool = True,
        variable_name: Optional[str] = None,
        variable_id: Optional[int] = None,
        key_value: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        output_format: str = "json",
        report_name: Optional[str] = None,
        list_reports: bool = False,
        variable_ids: Optional[List[int]] = None,
        variable_names: Optional[List[str]] = None,
        output_path: Optional[str] = None,  # Deprecated for visualize_output
        sql_paths: Optional[List[str]] = None,
        labels: Optional[List[str]] = None,
        baseline_index: int = 0,
    ) -> str:
        """Post-processing tools for analyzing EnergyPlus simulation outputs.

        Actions:
        - list_output_files: List and analyze all output files in a directory
        - parse_errors: Parse and analyze error files
        - query_sql_variables: Query available variables/meters in SQLite database
        - query_sql_timeseries: Query time-series data from SQLite database
        - query_sql_tabular: Query tabular reports from SQLite database
        - visualize_output: Create interactive HTML plot from SQLite time-series data (returns HTML string)
        - results_summary: One run's building-level results: site and source energy, EUI,
          end uses and fuels, unmet hours, peak demand, error counts
        - compare_runs: Compare two or more runs against a baseline (deltas and percent
          for energy, EUI, unmet hours, peaks; end-use changes; warnings when runs differ)
        - capabilities: Show available actions and parameters

        Args:
            action: The operation to perform
            output_directory: Directory containing simulation output files
            err_file_path: Path to .err file for error parsing
            idf_name: IDF filename to filter outputs
            file_type: Type of CSV file (auto/meter/variable)
            custom_title: Custom title for visualization
            sql_path: Path to SQLite output file
            frequency: Data frequency filter (Hourly/Daily/Monthly/RunPeriod)
            is_meter: Filter for meters (True) or variables (False)
            name_filter: Filter variable/meter names (case-insensitive substring)
            include_summary: Include summary statistics
            variable_name: Specific variable name to query
            variable_id: Specific variable ID to query
            key_value: Key value for variable query
            start_date: Start date for time-series filtering (YYYY-MM-DD)
            end_date: End date for time-series filtering (YYYY-MM-DD)
            output_format: Output format (json/csv)
            report_name: Specific report name to query
            list_reports: List available reports
            variable_ids: List of variable IDs for visualization
            variable_names: List of variable names for visualization
            sql_paths: SQLite outputs to compare (compare_runs), baseline first by default
            labels: Names for the runs in compare_runs (default: each file's folder name)
            baseline_index: Which of sql_paths is the baseline (compare_runs, default 0)
        """
        if action == "capabilities":
            return json.dumps({
                "tool": "post_processing",
                "actions": [
                    {"name": "list_output_files", "required": ["output_directory"], "optional": ["idf_name"], "description": "List and analyze all simulation output files with recommendations"},
                    {"name": "parse_errors", "required": ["err_file_path"], "optional": [], "description": "Parse and analyze error/warning file"},
                    {"name": "query_sql_variables", "required": ["sql_path"], "optional": ["frequency", "is_meter", "name_filter", "include_summary"], "description": "Query available variables/meters in SQLite database with filtering and summary"},
                    {"name": "query_sql_timeseries", "required": ["sql_path"], "optional": ["variable_name", "variable_id", "key_value", "start_date", "end_date", "output_format"], "description": "Query time-series data from SQLite database"},
                    {"name": "query_sql_tabular", "required": ["sql_path"], "optional": ["report_name", "list_reports"], "description": "Query tabular reports from SQLite database"},
                    {"name": "visualize_output", "required": ["sql_path"], "optional": ["variable_ids", "variable_names", "start_date", "end_date", "custom_title"], "description": "Create interactive HTML plot from SQLite time-series data (returns HTML string)"},
                    {"name": "results_summary", "required_one_of": ["sql_path", "output_directory"], "optional": [], "description": "Building-level results of one run: site/source energy, EUI, end uses, fuels, unmet hours, peak demand, error counts"},
                    {"name": "compare_runs", "required": ["sql_paths"], "optional": ["labels", "baseline_index"], "description": "Compare two or more runs against a baseline: deltas and percent changes, end-use changes, warnings when floor area or run periods differ"}
                ],
            }, indent=2)
        if action == "list_output_files":
            if not output_directory:
                return "Missing required parameter: output_directory"
            result = ep_manager.list_output_files(output_directory, idf_name)
            return result
        if action == "parse_errors":
            if not err_file_path:
                return "Missing required parameter: err_file_path"
            result = ep_manager.parse_simulation_errors(err_file_path)
            return json.dumps(result, indent=2)
        if action == "query_sql_variables":
            if not sql_path:
                return "Missing required parameter: sql_path"
            result = ep_manager.query_sql_variables(
                sql_path=sql_path,
                frequency=frequency,
                is_meter=is_meter,
                name_filter=name_filter,
                include_summary=include_summary
            )
            return result
        if action == "query_sql_timeseries":
            if not sql_path:
                return "Missing required parameter: sql_path"
            result = ep_manager.query_sql_timeseries(
                sql_path=sql_path,
                variable_name=variable_name,
                variable_id=variable_id,
                key_value=key_value,
                start_date=start_date,
                end_date=end_date,
                output_format=output_format
            )
            return result
        if action == "query_sql_tabular":
            if not sql_path:
                return "Missing required parameter: sql_path"
            result = ep_manager.query_sql_tabular(
                sql_path=sql_path,
                report_name=report_name,
                list_reports=list_reports
            )
            return result
        if action == "visualize_output":
            if not sql_path:
                return "Missing required parameter: sql_path"
            result = ep_manager.visualize_output(
                sql_path=sql_path,
                variable_ids=variable_ids,
                variable_names=variable_names,
                start_date=start_date,
                end_date=end_date,
                custom_title=custom_title,
                output_path=output_path
            )
            return result
        if action == "results_summary":
            if not sql_path and not output_directory:
                return "Missing required parameter: sql_path or output_directory"
            try:
                resolved = _resolve_sql(sql_path) if sql_path else str(sql_in_directory(output_directory))
                return json.dumps(summarize_sql(resolved), indent=2)
            except (FileNotFoundError, ValueError, sqlite3.Error) as exc:
                return json.dumps({"success": False, "error": str(exc)}, indent=2)
        if action == "compare_runs":
            if not sql_paths or len(sql_paths) < 2:
                return "Missing required parameter: sql_paths (two or more SQLite files)"
            if labels is not None and len(labels) != len(sql_paths):
                return "labels must have one entry for each of sql_paths"
            try:
                resolved = [_resolve_sql(path) for path in sql_paths]
                names = labels or _default_labels(resolved)
                runs = [(name, summarize_sql(path)) for name, path in zip(names, resolved)]
                return json.dumps(compare_summaries(runs, baseline_index=baseline_index), indent=2)
            except (FileNotFoundError, ValueError, sqlite3.Error) as exc:
                return json.dumps({"success": False, "error": str(exc)}, indent=2)
        return f"Unsupported action: {action}"

    def _resolve_sql(path: str) -> str:
        return resolve_path(config, path, file_types=[".sql"], description="SQLite output database")

