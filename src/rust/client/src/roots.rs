// Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
// Licensed under the Apache License, Version 2.0 (see LICENSE).

//! Lists source roots for `pants roots` without Python or pantsd, mirroring `all_roots` in
//! `pants/source/source_root.py`. Anything it cannot answer identically falls back to Python.
//!
//! The defaults below repeat Python's registrations; `test_native_roots_defaults` pins them.

use std::collections::{BTreeSet, HashMap, HashSet};
use std::path::Path;
use std::sync::Arc;

use fs::{
    GitignoreStyleExcludes, GlobExpansionConjunction, GlobMatching, PathStat, PreparedPathGlobs,
    StrictGlobMatching, SymlinkBehavior,
};
use options::{Args, BuildRoot, GoalInfo, OptionId, OptionParser, Scope, option_id};
use parking_lot::Mutex;

const GOAL_NAME: &str = "roots";

const DEFAULT_ROOT_PATTERNS: [&str; 9] = [
    "/",
    "src",
    "src/python",
    "src/py",
    "src/thrift",
    "src/protobuf",
    "src/protos",
    "src/scala",
    "src/java",
];

const DEFAULT_PANTS_IGNORE: [&str; 5] = [".*/", "/dist/", "__pycache__", "!.semgrep/", "!.github/"];

/// Pants-owned directories that are always ignored, with defaults relative to the build root.
const IGNORED_PANTS_DIRS: [(&str, &str); 3] = [
    ("workdir", ".pants.d/workdir"),
    ("distdir", "dist"),
    ("subprocessdir", ".pants.d/pids"),
];

const DEFAULT_LINE_SEP: &str = "\\n";

/// Each symlink costs a glob expansion that rescans its ancestors; past this many, Python's
/// memoized expansion is faster.
const MAX_SYMLINKS: usize = 100;

const LOG_LEVELS: [&str; 5] = ["trace", "debug", "info", "warn", "error"];

/// Global flags Python accepts before the goal that feed the listing or cannot change it.
const GLOBAL_FLAGS: [&str; 18] = [
    "--pants-ignore",
    "--pants-ignore-use-gitignore",
    "--no-pants-ignore-use-gitignore",
    "--pants-workdir",
    "--pants-distdir",
    "--pants-subprocessdir",
    "--pants-config-files",
    "--pantsrc",
    "--no-pantsrc",
    "--pantsrc-files",
    "--pantsd",
    "--no-pantsd",
    "--verify-config",
    "--no-verify-config",
    "--dynamic-ui",
    "--no-dynamic-ui",
    "--colors",
    "--no-colors",
];

/// Scope-qualified flags, which Python accepts on either side of the goal.
const SCOPED_FLAGS: [&str; 2] = ["--source-root-patterns", "--source-marker-filenames"];

/// Whether every flag is one this module accounts for, in a position where Python accepts it.
fn flags_are_understood(args: &[String]) -> bool {
    let mut after_goal = false;
    args.iter().all(|arg| {
        if arg == GOAL_NAME {
            after_goal = true;
            return true;
        }
        if !arg.starts_with('-') {
            return true;
        }
        let key = arg.split_once('=').map_or(arg.as_str(), |(key, _)| key);
        SCOPED_FLAGS.contains(&key)
            || (!after_goal
                && (GLOBAL_FLAGS.contains(&key) || key == "--level" || is_level_switch(arg)))
    })
}

fn is_level_switch(arg: &str) -> bool {
    matches!(
        arg.strip_prefix("-l")
            .map(|l| l.strip_prefix('=').unwrap_or(l)),
        Some(level) if LOG_LEVELS.contains(&level)
    )
}

/// The roots to print, or `None` when only a full Pants run can answer exactly as Python would.
pub async fn list_roots(build_root: &BuildRoot, args: &[String]) -> Option<Vec<String>> {
    list_roots_with_env(build_root, args, options::Env::capture_lossy().0).await
}

async fn list_roots_with_env(
    build_root: &BuildRoot,
    args: &[String],
    env: options::Env,
) -> Option<Vec<String>> {
    if !args.iter().any(|arg| arg == GOAL_NAME) || !flags_are_understood(args) {
        return None;
    }
    // Any error defers to Python, which reports it in its own words.
    try_list_roots(build_root, args, env).await.ok().flatten()
}

async fn try_list_roots(
    build_root: &BuildRoot,
    args: &[String],
    env: options::Env,
) -> Result<Option<Vec<String>>, String> {
    // Only `roots` is a known goal here, so any other goal word lands in `unknown_goals` and
    // declines the fast path.
    let parser = OptionParser::new(
        Args::new(args.iter().cloned()),
        env,
        None,
        true,
        false,
        Some(build_root.clone()),
        None,
        Some(vec![GoalInfo::new(
            GOAL_NAME,
            false,
            false,
            std::iter::empty(),
        )]),
    )?;
    let command = &parser.command;
    if command.goals != [GOAL_NAME]
        || command.builtin_or_auxiliary_goal.is_some()
        || !command.unknown_goals.is_empty()
        || !command.specs.is_empty()
        || command.passthru.is_some()
    {
        return Ok(None);
    }
    // The flag allowlist saw the arguments before alias expansion, and only Python rejects aliases
    // that shadow a registered goal or flag.
    let aliases = parser
        .parse_dict(&option_id!(["cli"], "alias"), HashMap::new())?
        .value;
    if args.iter().any(|arg| aliases.contains_key(arg)) {
        return Ok(None);
    }
    if parser.parse_bool(&option_id!("pants", "ng"), false)?.value
        || parser.parse_bool(&option_id!("loop"), false)?.value
        || parser
            .parse_string_optional(&option_id!(["roots"], "output", "file"), None)?
            .value
            .is_some()
        || parser
            .parse_string(&option_id!(["roots"], "sep"), DEFAULT_LINE_SEP)?
            .value
            != DEFAULT_LINE_SEP
    {
        return Ok(None);
    }
    validate_ignored_options(&parser)?;

    let root_patterns = parser
        .parse_string_list(
            &option_id!(["source"], "root", "patterns"),
            DEFAULT_ROOT_PATTERNS.map(str::to_owned).to_vec(),
        )?
        .value;
    let marker_filenames = parser
        .parse_string_list(&option_id!(["source"], "marker", "filenames"), vec![])?
        .value;
    let Some(matcher) = RootPatternMatcher::new(&root_patterns) else {
        return Ok(None);
    };
    // Python raises for the first three, and its error is the one users should see. It expands
    // markers as globs, which the literal name matching below does not.
    if marker_filenames
        .iter()
        .any(|m| m.is_empty() || m == "." || m == ".." || m.contains(['/', '*', '!', '?', '[']))
    {
        return Ok(None);
    }

    let ignorer = ignorer(&parser, build_root)?;
    let fs = Arc::new(fs::FS::new(
        build_root.as_path(),
        ignorer.clone(),
        task_executor::Executor::new(),
    )?);
    let walks_everything = root_patterns.iter().any(|p| p == "/");
    let all_globs = pattern_globs(&root_patterns);
    // Parse even the globs the walk makes redundant, so one Python rejects still defers to it. An
    // exclusion such as `!src/` from `/!src` would also prune the walk, which it does not model.
    PreparedPathGlobs::create(
        all_globs.clone(),
        StrictGlobMatching::Ignore,
        GlobExpansionConjunction::AnyMatch,
    )?;
    if all_globs.iter().any(|g| g.starts_with('!')) {
        return Ok(None);
    }
    let anchored_globs: Vec<String> = all_globs.into_iter().filter(|g| g != "**").collect();
    let markers: HashSet<&str> = marker_filenames.iter().map(String::as_str).collect();

    let mut pattern_paths = Paths::default();
    let mut marker_paths = Paths::default();
    if walks_everything || !markers.is_empty() {
        let root = build_root.as_path().to_owned();
        let walked = tokio::task::spawn_blocking(move || walk(&root, &ignorer))
            .await
            .map_err(|e| e.to_string())??;
        // `Pattern::escape` leaves a leading `!`, which would turn the link's globs into excludes.
        if walked.links.len() > MAX_SYMLINKS || walked.links.iter().any(|l| l.starts_with('!')) {
            return Ok(None);
        }
        marker_paths.files.extend(
            walked
                .files
                .into_iter()
                .filter(|f| markers.contains(file_name(f))),
        );
        if walks_everything {
            pattern_paths.dirs.extend(walked.dirs);
        }
        let mut link_marker_globs = Vec::new();
        let mut link_dir_globs = Vec::new();
        for link in walked.links {
            let escaped = glob::Pattern::escape(&link);
            link_marker_globs.extend(markers.iter().map(|m| format!("{escaped}/**/{m}")));
            if markers.contains(file_name(&link)) {
                link_marker_globs.push(escaped.clone());
            }
            if walks_everything {
                link_dir_globs.push(format!("{escaped}/**"));
                link_dir_globs.push(escaped);
            }
        }
        // One expansion per kind, not per link, so the engine scans the links concurrently.
        marker_paths
            .files
            .extend(expand(&fs, link_marker_globs).await?.files);
        pattern_paths
            .dirs
            .extend(expand(&fs, link_dir_globs).await?.dirs);
    }
    // Under `/` the walk has already found every directory these globs could, and each glob is
    // another full-tree scan.
    if !walks_everything {
        pattern_paths
            .dirs
            .extend(expand(&fs, anchored_globs).await?.dirs);
    }

    let marker_dirs: HashSet<String> = marker_paths
        .files
        .iter()
        .map(|f| parent(f).to_owned())
        .collect();
    let mut resolver = RootResolver {
        matcher,
        has_markers: !markers.is_empty(),
        marker_dirs,
        resolved: HashMap::new(),
        globbed_a_path: false,
    };
    let roots: BTreeSet<String> = pattern_paths
        .dirs
        .iter()
        .chain(marker_paths.files.iter())
        .filter_map(|path| resolver.resolve(path))
        .collect();
    if resolver.globbed_a_path {
        return Ok(None);
    }
    Ok(Some(roots.into_iter().collect()))
}

/// Parses the accepted options that do not affect the listing, so an invalid value from any
/// source defers to Python, which reports it.
fn validate_ignored_options(parser: &OptionParser) -> Result<(), String> {
    for id in [
        option_id!("pantsd"),
        option_id!("pantsrc"),
        option_id!("verify", "config"),
        option_id!("dynamic", "ui"),
        option_id!("colors"),
    ] {
        parser.parse_bool(&id, true)?;
    }
    let level = parser
        .parse_string(&option_id!(-'l', "level"), "info")?
        .value;
    if !LOG_LEVELS.contains(&level.as_str()) {
        return Err(format!("Not a valid log level: {level}"));
    }
    Ok(())
}

#[derive(Default)]
struct Walk {
    dirs: Vec<String>,
    files: Vec<String>,
    links: Vec<String>,
}

/// Lists what the engine's `**` glob reaches short of symlinks, ignoring as `PosixFS` does, several
/// times faster than the engine's async walk. Symlinks are left for the engine to expand.
fn walk(root: &Path, ignorer: &Arc<GitignoreStyleExcludes>) -> Result<Walk, String> {
    let root = root
        .canonicalize()
        .map_err(|e| format!("Could not canonicalize {}: {e}", root.display()))?;
    let walked = Mutex::new(Walk::default());
    let error = Mutex::new(None);
    let filter_root = root.clone();
    let filter_ignorer = ignorer.clone();
    ignore::WalkBuilder::new(&root)
        .standard_filters(false)
        .filter_entry(move |entry| {
            let rel = entry
                .path()
                .strip_prefix(&filter_root)
                .unwrap_or(entry.path());
            let is_dir = entry.file_type().is_some_and(|t| t.is_dir());
            !filter_ignorer.is_ignored_path(rel, is_dir)
        })
        .build_parallel()
        .run(|| {
            Box::new(|entry| {
                let entry = match entry {
                    Ok(entry) if entry.depth() > 0 => entry,
                    Ok(_) => return ignore::WalkState::Continue,
                    Err(err) => {
                        *error.lock() = Some(err.to_string());
                        return ignore::WalkState::Quit;
                    }
                };
                let rel = entry.path().strip_prefix(&root).unwrap_or(entry.path());
                let Ok(rel) = path_string(rel) else {
                    *error.lock() = Some(format!("Non-UTF-8 path: {}", rel.display()));
                    return ignore::WalkState::Quit;
                };
                let mut walked = walked.lock();
                match entry.file_type() {
                    Some(t) if t.is_symlink() => walked.links.push(rel),
                    Some(t) if t.is_dir() => walked.dirs.push(rel),
                    Some(t) if t.is_file() => walked.files.push(rel),
                    _ => {}
                }
                ignore::WalkState::Continue
            })
        });
    match error.into_inner() {
        Some(err) => Err(err),
        None => Ok(walked.into_inner()),
    }
}

fn file_name(path: &str) -> &str {
    path.rsplit_once('/').map_or(path, |(_, name)| name)
}

/// The engine's ignore rules: `pants_ignore` and Pants-owned dirs over any gitignore files.
fn ignorer(
    parser: &OptionParser,
    build_root: &BuildRoot,
) -> Result<Arc<GitignoreStyleExcludes>, String> {
    let build_root_str = build_root.convert_to_string()?;
    let mut patterns = parser
        .parse_string_list(
            &option_id!("pants", "ignore"),
            DEFAULT_PANTS_IGNORE.map(str::to_owned).to_vec(),
        )?
        .value;
    for (name, default) in IGNORED_PANTS_DIRS {
        let default = Path::new(&build_root_str).join(default);
        let dir = parser
            .parse_string(
                &OptionId::new(Scope::Global, ["pants", name].iter(), None)?,
                &default.to_string_lossy(),
            )?
            .value;
        if let Some(rel) = fast_relpath_optional(&dir, &build_root_str) {
            let rel = rel.trim_end_matches('/');
            if !rel.is_empty() {
                patterns.push(format!("/{rel}"));
            }
        }
    }
    let gitignore_files = if parser
        .parse_bool(&option_id!("pants", "ignore", "use", "gitignore"), true)?
        .value
    {
        GitignoreStyleExcludes::gitignore_file_paths(build_root.as_path())
    } else {
        vec![]
    };
    GitignoreStyleExcludes::create_with_gitignore_files(patterns, gitignore_files)
}

/// Port of `pants.util.dirutil.fast_relpath_optional`.
fn fast_relpath_optional<'a>(path: &'a str, start: &str) -> Option<&'a str> {
    if start.is_empty() {
        return Some(path);
    }
    let prefix = start.strip_suffix('/').unwrap_or(start);
    let rest = path.strip_prefix(prefix)?;
    if rest.is_empty() {
        Some(rest)
    } else {
        rest.strip_prefix('/')
    }
}

fn pattern_globs(root_patterns: &[String]) -> Vec<String> {
    let globs: BTreeSet<String> = root_patterns
        .iter()
        .map(|pattern| {
            if pattern == "/" {
                "**".to_owned()
            } else if let Some(anchored) = pattern.strip_prefix('/') {
                format!("{anchored}/")
            } else {
                format!("**/{pattern}/")
            }
        })
        .collect();
    globs.into_iter().collect()
}

#[derive(Default)]
struct Paths {
    files: Vec<String>,
    dirs: Vec<String>,
}

/// Expands globs the way the engine's `Paths` intrinsic does.
async fn expand(fs: &Arc<fs::FS>, globs: Vec<String>) -> Result<Paths, String> {
    let mut paths = Paths::default();
    if globs.is_empty() {
        return Ok(paths);
    }
    let globs = PreparedPathGlobs::create(
        globs,
        StrictGlobMatching::Ignore,
        GlobExpansionConjunction::AnyMatch,
    )?;
    let stats = fs
        .expand_globs(globs, SymlinkBehavior::Oblivious, None)
        .await
        .map_err(|e| e.to_string())?;
    for stat in stats {
        match stat {
            PathStat::File { path, .. } => paths.files.push(path_string(&path)?),
            PathStat::Dir { path, .. } => paths.dirs.push(path_string(&path)?),
            PathStat::Link { path, .. } => {
                return Err(format!("Unexpected symlink from glob: {}", path.display()));
            }
        }
    }
    Ok(paths)
}

fn path_string(path: &Path) -> Result<String, String> {
    path.to_str()
        .map(|p| if p.is_empty() { "." } else { p }.to_owned())
        .ok_or_else(|| format!("Non-UTF-8 path: {}", path.display()))
}

/// The parent of a relative path in `PurePath` terms, where the parent of `a` is `.`.
fn parent(path: &str) -> &str {
    match path.rsplit_once('/') {
        Some((parent, _)) => parent,
        None => ".",
    }
}

/// Port of `matches_root_patterns`, which is `PurePath.match` on `/<path>`: relative patterns match
/// trailing segments, anchored ones every segment, and `**` acts as `*`.
struct RootPatternMatcher {
    patterns: Vec<(bool, Vec<glob::Pattern>)>,
}

impl RootPatternMatcher {
    /// Returns `None` for any pattern that Python rejects or that `glob::Pattern` reads
    /// differently from `fnmatch`, so that Python reports it.
    fn new(root_patterns: &[String]) -> Option<Self> {
        let mut patterns = Vec::with_capacity(root_patterns.len());
        for pattern in root_patterns {
            let segments: Vec<&str> = pattern
                .split('/')
                .filter(|s| !s.is_empty() && *s != ".")
                .collect();
            let anchored = pattern.starts_with('/');
            if segments.contains(&"..") || (segments.is_empty() && !anchored) {
                return None;
            }
            // Python matches against `/` plus the path, so a leading class like `[!x]` can match
            // that `/`, which this matcher never sees.
            if !anchored && segments[0].contains('[') {
                return None;
            }
            let globs = segments
                .into_iter()
                .map(|s| glob::Pattern::new(if s == "**" { "*" } else { s }).ok())
                .collect::<Option<Vec<_>>>()?;
            patterns.push((anchored, globs));
        }
        Some(Self { patterns })
    }

    fn matches(&self, path: &str) -> bool {
        let parts: Vec<&str> = if path == "." {
            vec![]
        } else {
            path.split('/').collect()
        };
        let options = glob::MatchOptions {
            case_sensitive: true,
            require_literal_separator: true,
            require_literal_leading_dot: false,
        };
        self.patterns.iter().any(|(anchored, globs)| {
            let fits = if *anchored {
                globs.len() == parts.len()
            } else {
                globs.len() <= parts.len()
            };
            fits && globs
                .iter()
                .rev()
                .zip(parts.iter().rev())
                .all(|(glob, part)| glob.matches_with(part, options))
        })
    }
}

/// Port of the `get_optional_source_root` rule: the nearest path at or above the given one that
/// matches a pattern or directly contains a marker file.
struct RootResolver {
    matcher: RootPatternMatcher,
    has_markers: bool,
    marker_dirs: HashSet<String>,
    resolved: HashMap<String, Option<String>>,
    /// Set when Python would read a path as a glob while looking for markers in it, which the
    /// literal `marker_dirs` lookup cannot reproduce.
    globbed_a_path: bool,
}

impl RootResolver {
    fn resolve(&mut self, path: &str) -> Option<String> {
        if let Some(root) = self.resolved.get(path) {
            return root.clone();
        }
        let matches_pattern = self.matcher.matches(path);
        if !matches_pattern
            && self.has_markers
            && (path.contains(['*', '?', '[']) || path.starts_with('!'))
        {
            self.globbed_a_path = true;
        }
        let root = if matches_pattern || self.marker_dirs.contains(path) {
            Some(path.to_owned())
        } else if path == "." {
            None
        } else {
            self.resolve(parent(path))
        };
        self.resolved.insert(path.to_owned(), root.clone());
        root
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn matcher(patterns: &[&str]) -> RootPatternMatcher {
        RootPatternMatcher::new(&patterns.iter().map(|p| p.to_string()).collect::<Vec<_>>())
            .unwrap()
    }

    #[test]
    fn relative_patterns_match_trailing_segments() {
        let m = matcher(&["src/python", "src/*"]);
        assert!(m.matches("src/python"));
        assert!(m.matches("project/src/python"));
        assert!(m.matches("src/java"));
        assert!(!m.matches("src"));
        assert!(!m.matches("src/python/foo"));
    }

    #[test]
    fn anchored_patterns_match_every_segment() {
        let m = matcher(&["/src/python", "/3rdparty/*"]);
        assert!(m.matches("src/python"));
        assert!(!m.matches("project/src/python"));
        assert!(m.matches("3rdparty/python"));
        assert!(!m.matches("3rdparty"));
    }

    #[test]
    fn buildroot_pattern_matches_only_the_buildroot() {
        let m = matcher(&["/"]);
        assert!(m.matches("."));
        assert!(!m.matches("src"));
    }

    #[test]
    fn invalid_patterns_decline() {
        assert!(RootPatternMatcher::new(&["src/../x".to_owned()]).is_none());
        assert!(RootPatternMatcher::new(&["".to_owned()]).is_none());
        assert!(RootPatternMatcher::new(&["[!x]/src".to_owned()]).is_none());
    }

    #[test]
    fn resolves_to_nearest_root() {
        let mut resolver = RootResolver {
            matcher: matcher(&["/"]),
            has_markers: true,
            marker_dirs: HashSet::from(["a/b".to_owned()]),
            resolved: HashMap::new(),
            globbed_a_path: false,
        };
        assert_eq!(resolver.resolve("a/b/c"), Some("a/b".to_owned()));
        assert_eq!(resolver.resolve("a"), Some(".".to_owned()));
    }

    #[test]
    fn relpath_matches_python() {
        assert_eq!(fast_relpath_optional("/r/dist", "/r"), Some("dist"));
        assert_eq!(fast_relpath_optional("/r/dist", "/r/"), Some("dist"));
        assert_eq!(fast_relpath_optional("/r", "/r"), Some(""));
        assert_eq!(fast_relpath_optional("/rx/dist", "/r"), None);
        assert_eq!(fast_relpath_optional("dist", "/r"), None);
    }

    fn args(args: &[&str]) -> Vec<String> {
        args.iter().map(|a| a.to_string()).collect()
    }

    #[test]
    fn flags_python_accepts() {
        assert!(flags_are_understood(&args(&[
            "--no-pantsd",
            "-ldebug",
            "roots"
        ])));
        assert!(flags_are_understood(&args(&["-l=debug", "roots"])));
        assert!(flags_are_understood(&args(&[
            "--pants-ignore=['/x/']",
            "roots",
            "--source-root-patterns=['/src']"
        ])));
    }

    #[test]
    fn flags_python_rejects_or_we_do_not_handle() {
        assert!(!flags_are_understood(&args(&[
            "roots",
            "--pants-ignore=['/x/']"
        ])));
        assert!(!flags_are_understood(&args(&["roots", "--sep=,"])));
        assert!(!flags_are_understood(&args(&["roots", "--help"])));
        assert!(!flags_are_understood(&args(&["-v", "roots"])));
        assert!(!flags_are_understood(&args(&["--no-such-flag", "roots"])));
    }

    #[tokio::test]
    async fn declines_what_python_handles_differently() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join("pants.toml"), "").unwrap();
        std::fs::create_dir(dir.path().join("a")).unwrap();
        let build_root = BuildRoot::for_path(dir.path().to_owned());
        // An empty environment, so CI's `PANTS_*` settings do not reach the parser.
        let list = async |a: &[&str]| {
            list_roots_with_env(
                &build_root,
                &args(a),
                options::Env::new(std::collections::BTreeMap::new()),
            )
            .await
        };

        assert_eq!(list(&["roots"]).await, Some(vec![".".to_owned()]));
        assert_eq!(list(&["--level=bogus", "roots"]).await, None);
        assert_eq!(list(&["--pantsd=maybe", "roots"]).await, None);
        for patterns in ["['/', '//a']", "['/', '/!a']"] {
            let patterns = format!("--source-root-patterns={patterns}");
            assert_eq!(list(&["roots", &patterns]).await, None);
        }
        let no_patterns = "--source-root-patterns=[]";
        for markers in ["['?']", "['.']", "['..']"] {
            let markers = format!("--source-marker-filenames={markers}");
            assert_eq!(list(&["roots", no_patterns, &markers]).await, None);
        }

        // Python reads `app/[id]/M` as a glob when it looks for the marker there.
        std::fs::create_dir_all(dir.path().join("app/[id]")).unwrap();
        std::fs::write(dir.path().join("app/[id]/M"), "").unwrap();
        let markers = "--source-marker-filenames=['M']";
        assert_eq!(list(&["roots", no_patterns, markers]).await, None);

        std::fs::remove_dir_all(dir.path().join("app")).unwrap();
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink("a", dir.path().join("!x")).unwrap();
            assert_eq!(list(&["roots"]).await, None);
            std::fs::remove_file(dir.path().join("!x")).unwrap();
        }

        std::fs::write(dir.path().join("pants.toml"), "[GLOBAL]\nloop = true\n").unwrap();
        assert_eq!(list(&["roots"]).await, None);

        std::fs::write(
            dir.path().join("pants.toml"),
            "[cli.alias]\nhh = \"--help\"\n--pantsd = \"--help\"\n",
        )
        .unwrap();
        assert_eq!(list(&["hh", "roots"]).await, None);
        assert_eq!(list(&["--pantsd", "roots"]).await, None);
        std::fs::write(
            dir.path().join("pants.toml"),
            "[cli.alias]\nhh = \"--help\"\n",
        )
        .unwrap();
        assert_eq!(list(&["roots"]).await, Some(vec![".".to_owned()]));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn walks_like_python() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        for d in ["a", "ignored", ".hidden", "dist", "src/python/x"] {
            std::fs::create_dir_all(root.join(d)).unwrap();
        }
        for f in [
            "pants.toml",
            "a/M",
            "ignored/M",
            ".hidden/M",
            "dist/M",
            "src/python/x/f",
        ] {
            std::fs::write(root.join(f), "").unwrap();
        }
        std::fs::write(root.join(".gitignore"), "ignored/\n").unwrap();
        std::os::unix::fs::symlink("a", root.join("link")).unwrap();
        let build_root = BuildRoot::for_path(root.to_owned());
        let list = async |a: &[&str]| {
            let env = options::Env::new(std::collections::BTreeMap::new());
            list_roots_with_env(&build_root, &args(a), env).await
        };
        let markers = "--source-marker-filenames=['M']";

        // Expected values are Python's output for this layout.
        let owned = |roots: &[&str]| Some(roots.iter().map(|r| r.to_string()).collect());
        assert_eq!(
            list(&["roots", markers]).await,
            owned(&["a", "link", "src", "src/python"])
        );
        assert_eq!(
            list(&["roots", markers, "--source-root-patterns=[]"]).await,
            owned(&["a", "link"])
        );
    }
}
