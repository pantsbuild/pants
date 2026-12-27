// Copyright 2021 Pants project contributors (see CONTRIBUTORS.md).
// Licensed under the Apache License, Version 2.0 (see LICENSE).

use std::collections::BTreeMap;

use docker::docker::{DOCKER, IMAGE_PULL_CACHE, ImagePullPolicy, ImagePullScope};
use process_execution::Platform;
use pyo3::Bound;
use pyo3::prelude::{PyAnyMethods, PyModule, PyResult, Python, pyfunction, wrap_pyfunction};
use pyo3::types::{PyModuleMethods, PyString};

use crate::externs::{self, PyGeneratorResponseNativeCall};
use crate::nodes::task_get_context;
use crate::python::{Failure, Value};

pub fn register(_py: Python, m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(docker_resolve_image, m)?)?;

    Ok(())
}

fn merge_credential_env(
    mut base_env: BTreeMap<String, String>,
    extra_env: BTreeMap<String, String>,
) -> BTreeMap<String, String> {
    for (key, value) in extra_env {
        if key == "PATH" {
            let merged_path = match base_env.get("PATH") {
                Some(existing) if !existing.is_empty() && !value.is_empty() => {
                    let sep = if cfg!(windows) { ";" } else { ":" };
                    format!("{value}{sep}{existing}")
                }
                Some(existing) if value.is_empty() => existing.clone(),
                _ => value,
            };
            base_env.insert(key, merged_path);
        } else {
            base_env.insert(key, value);
        }
    }
    base_env
}

fn extract_str_mapping(obj: &Bound<'_, pyo3::PyAny>) -> PyResult<BTreeMap<String, String>> {
    let mut map = BTreeMap::new();
    for item in obj.call_method0("items")?.try_iter()? {
        if let Ok((k, v)) = item?.extract::<(String, String)>() {
            map.insert(k, v);
        }
    }
    Ok(map)
}

#[pyfunction]
fn docker_resolve_image(docker_request: Value) -> PyGeneratorResponseNativeCall {
    PyGeneratorResponseNativeCall::new(async move {
        let context = task_get_context();

        let types = &context.core.types;
        let docker_resolve_image_result = types.docker_resolve_image_result;
        let session_values = context.session.session_values();

        let (image_name, platform, credential_env) = Python::attach(|py| {
            let py_docker_request = docker_request.bind(py);
            let image_name: String = externs::getattr(py_docker_request, "image_name").unwrap();
            let platform: String = externs::getattr(py_docker_request, "platform").unwrap();
            let extra_env: BTreeMap<String, String> = py_docker_request
                .getattr("env")
                .and_then(|v| extract_str_mapping(&v))
                .unwrap_or_default();

            // Use the current client session's CompleteEnvironmentVars as the base environment
            // rather than pantsd's scrubbed process env, so credential helper env vars such as
            // CLOUDSDK_CONFIG, AWS_*, and updated DOCKER_CONFIG/PATH are available.
            let base_env: BTreeMap<String, String> = py
                .import("pants.engine.env_vars")
                .and_then(|m| m.getattr("CompleteEnvironmentVars"))
                .and_then(|cls| session_values.bind(py).call_method1("get", (cls,)))
                .and_then(|v| {
                    if v.is_none() {
                        Ok(None)
                    } else {
                        extract_str_mapping(&v).map(Some)
                    }
                })
                .ok()
                .flatten()
                .unwrap_or_else(|| {
                    std::env::vars_os()
                        .filter_map(|(k, v)| Some((k.into_string().ok()?, v.into_string().ok()?)))
                        .collect()
                });

            let credential_env = merge_credential_env(base_env, extra_env);
            (image_name, platform, credential_env)
        });

        let platform = Platform::try_from(platform)?;

        let docker = DOCKER.get().await?;
        let image_pull_scope = ImagePullScope::new(context.session.build_id());

        // Ensure that the image has been pulled.
        IMAGE_PULL_CACHE
            .pull_image(
                docker,
                &context.core.executor,
                &image_name,
                &platform,
                image_pull_scope,
                ImagePullPolicy::OnlyIfLatestOrMissing,
                Some(&credential_env),
            )
            .await
            .map_err(|err| format!("Failed to pull image `{image_name}`: {err}"))?;

        let image_metadata = docker.inspect_image(&image_name).await.map_err(|err| {
            format!(
                "Failed to resolve image ID for image `{}`: {:?}",
                image_name, err
            )
        })?;
        let image_id = image_metadata
            .id
            .ok_or_else(|| format!("Image does not exist: `{}`", image_name))?;

        Ok::<_, Failure>(Python::attach(|py| {
            externs::unsafe_call(
                py,
                docker_resolve_image_result,
                &[Value::from(&PyString::new(py, &image_id))],
            )
        }))
    })
}
