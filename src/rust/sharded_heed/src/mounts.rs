// Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
// Licensed under the Apache License, Version 2.0 (see LICENSE).

// A Linux bind mount can expose a single shard or file through the other backend without a
// symlink, a different device number, or an extra hard link. Compare the two layouts in the
// backing filesystems' coordinates. This needs no file access inside the inactive cache.
use std::fs;
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};

struct Mount<'a> {
    device: &'a [u8],
    root: PathBuf,
    target: PathBuf,
}

fn mount_path(field: &[u8]) -> PathBuf {
    let mut bytes = Vec::with_capacity(field.len());
    let mut rest = field;
    while let Some((&byte, tail)) = rest.split_first() {
        if let [
            b'\\',
            a @ b'0'..=b'3',
            b @ b'0'..=b'7',
            c @ b'0'..=b'7',
            remaining @ ..,
        ] = rest
        {
            bytes.push((a - b'0') * 64 + (b - b'0') * 8 + (c - b'0'));
            rest = remaining;
        } else {
            bytes.push(byte);
            rest = tail;
        }
    }
    PathBuf::from(std::ffi::OsStr::from_bytes(&bytes))
}

pub(super) fn check(root: &Path) -> io::Result<()> {
    check_table(root, &fs::read("/proc/self/mountinfo")?)
}

fn check_table(root: &Path, table: &[u8]) -> io::Result<()> {
    let mounts: Vec<_> = table
        .split(|b| *b == b'\n')
        .filter(|line| !line.is_empty())
        .map(|line| {
            let mut fields = line.split(|b| *b == b' ').skip(2);
            let (Some(device), Some(origin), Some(target)) =
                (fields.next(), fields.next(), fields.next())
            else {
                return Err(io::Error::other("Malformed Linux mount table"));
            };
            Ok(Mount {
                device,
                root: mount_path(origin),
                target: mount_path(target),
            })
        })
        .collect::<io::Result<_>>()?;
    if !mounts
        .iter()
        .any(|m| m.target != root && m.target.starts_with(root))
    {
        return Ok(());
    }
    let backing_paths = |p: PathBuf| -> io::Result<Vec<(&[u8], PathBuf)>> {
        let parent = mounts
            .iter()
            .filter(|m| p.starts_with(&m.target))
            .max_by_key(|m| m.target.as_os_str().len())
            .ok_or_else(|| io::Error::other("Store has no covering mount"))?;
        let mut paths = vec![(
            parent.device,
            parent.root.join(p.strip_prefix(&parent.target).unwrap()),
        )];
        paths.extend(
            mounts
                .iter()
                .filter(|m| m.target.starts_with(&p))
                .map(|m| (m.device, m.root.clone())),
        );
        Ok(paths)
    };
    let heed = backing_paths(root.join("heed"))?;
    for name in ["files", "directories", "cache", "immutable"] {
        for (dev, path) in backing_paths(root.join(name))? {
            if heed.iter().any(|(hdev, hpath)| {
                dev == *hdev && (path.starts_with(hpath) || hpath.starts_with(&path))
            }) {
                return Err(io::Error::other(format!(
                    "Mount aliases the heed and legacy store paths under {root:?}"
                )));
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn detects_bind_mounts_in_either_direction() {
        for alias in [
            "2 1 8:1 /cache/heed/files/0 /cache/files/0",
            "2 1 8:1 /cache/cache /cache/heed/cache",
            "2 1 8:1 /cache/heed/immutable/files/ab/file /cache/immutable/files/ab/file",
        ] {
            let table = format!("1 0 8:1 / / rw - ext4 /dev/a rw\n{alias} rw - ext4 /dev/a rw");
            assert!(check_table(Path::new("/cache"), table.as_bytes()).is_err());
        }
        assert!(
            check_table(
                Path::new("/cache"),
                b"1 0 8:1 / / rw\n2 1 8:2 / /cache/files rw"
            )
            .is_ok()
        );
    }
}
