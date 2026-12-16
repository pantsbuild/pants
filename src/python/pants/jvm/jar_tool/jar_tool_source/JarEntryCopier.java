// Copyright 2015 Pants project contributors (see CONTRIBUTORS.md).
// Licensed under the Apache License, Version 2.0 (see LICENSE).

package org.pantsbuild.tools.jar;

import com.google.common.base.Preconditions;
import com.google.common.io.ByteStreams;
import com.google.common.io.Closer;
import java.io.ByteArrayOutputStream;
import java.io.FilterInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.lang.reflect.Field;
import java.util.jar.JarEntry;
import java.util.jar.JarFile;
import java.util.jar.JarOutputStream;
import java.util.zip.CRC32;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;
import javax.annotation.Nullable;

/**
 * Copies jar entries from one jar to another without de-compressing and re-compressing when the
 * entries are {@link ZipEntry#DEFLATED}.
 *
 * <p>TODO(John Sirois): Add support for detecting applicability of the reflection tricks used and
 * thus allow for falling back to slow jar entry copying.
 */
final class JarEntryCopier {

  private static class FieldReader<T, V> {
    public static <T, V> FieldReader<T, V> create(Class<T> clazz, Class<V> fieldType, String name) {
      try {
        Field field = clazz.getDeclaredField(name);
        field.setAccessible(true);
        return new FieldReader<T, V>(field, fieldType);
      } catch (NoSuchFieldException e) {
        throw new RuntimeException(e);
      }
    }

    protected final Field field;
    private final Class<V> fieldType;

    FieldReader(Field field, Class<V> fieldType) {
      Preconditions.checkArgument(fieldType.isAssignableFrom(field.getType()));
      this.field = field;
      this.fieldType = fieldType;
    }

    @SuppressWarnings("unchecked") // already verified fieldType
    public V get(T instance) {
      try {
        return (V) field.get(instance);
      } catch (IllegalAccessException e) {
        throw new RuntimeException(e);
      }
    }

    public Class<V> getType() {
      return fieldType;
    }
  }

  private static class FieldAccessor<T, V> extends FieldReader<T, V> {
    public static <T, V> FieldAccessor<T, V> create(
        Class<T> clazz, Class<V> fieldType, String name) {

      try {
        Field field = clazz.getDeclaredField(name);
        field.setAccessible(true);
        return new FieldAccessor<T, V>(field, fieldType);
      } catch (NoSuchFieldException e) {
        throw new RuntimeException(e);
      }
    }

    FieldAccessor(Field field, Class<V> fieldType) {
      super(field, fieldType);
      Preconditions.checkArgument(field.getType().isAssignableFrom(fieldType));
    }

    public void set(T instance, V value) {
      try {
        field.set(instance, value);
      } catch (IllegalAccessException e) {
        throw new RuntimeException(e);
      }
    }
  }

  private static final FieldReader<FilterInputStream, InputStream> FIS_IN =
      FieldReader.create(FilterInputStream.class, InputStream.class, "in");

  private static final FieldReader<ZipOutputStream, CRC32> ZOS_CRC =
      FieldReader.create(ZipOutputStream.class, CRC32.class, "crc");

  private static final FieldAccessor<CRC32, Integer> CRC_VALUE =
      FieldAccessor.create(CRC32.class, int.class, "crc");

  private static final FieldAccessor<ZipEntry, String> ZE_NAME =
      FieldAccessor.create(ZipEntry.class, String.class, "name");

  private static final FieldReader<ZipEntry, Integer> ZE_FLAG =
      FieldReader.create(ZipEntry.class, int.class, "flag");

  private static final int DATA_DESCRIPTOR_FLAG = 1 << 3;

  private static final int EXTENDED_TIMESTAMP_TAG = 0x5455;

  private static final int NTFS_TAG = 0x000a;

  /**
   * Copy a jar entry to an output file without decompressing and re-compressing the entry when it
   * is {@link ZipEntry#DEFLATED}.
   *
   * @param jarOut The jar file being created or appended to.
   * @param name The resource name to write.
   * @param jarIn The input JarFile.
   * @param jarEntry The entry extracted from <code>jarIn</code>. The compression method passed in
   *     to this entry is preserved in the output file.
   * @param time The time to give the entry, which also drops its timestamp extra fields, or null to
   *     keep the entry's own time and extra fields.
   * @throws IOException if there is a problem reading from {@code jarIn} or writing to {@code
   *     jarOut}.
   */
  static void copyEntry(
      JarOutputStream jarOut, String name, JarFile jarIn, JarEntry jarEntry, @Nullable Long time)
      throws IOException {

    JarEntry outEntry = time == null ? new JarEntry(jarEntry) : normalizedEntry(jarEntry, time);
    ZE_NAME.set(outEntry, name);

    if (outEntry.isDirectory()) {
      outEntry.setMethod(ZipEntry.STORED);
      outEntry.setSize(0);
      outEntry.setCompressedSize(0);
      outEntry.setCrc(0);
      jarOut.putNextEntry(outEntry);
      jarOut.closeEntry();
    } else if (jarEntry.getMethod() == ZipEntry.STORED) {
      Closer closer = Closer.create();
      try {
        InputStream is = closer.register(jarIn.getInputStream(jarEntry));
        jarOut.putNextEntry(outEntry);
        ByteStreams.copy(is, jarOut);
      } catch (IOException e) {
        throw closer.rethrow(e);
      } finally {
        closer.close();
      }
      jarOut.closeEntry();
    } else if (usesDataDescriptor(jarEntry)) {
      copyEntrySlow(jarOut, name, jarIn, jarEntry, time);
    } else {
      Closer closer = Closer.create();
      try {
        // Grab the underlying stream so we can read the compressed bytes.
        FilterInputStream zis = (FilterInputStream) closer.register(jarIn.getInputStream(jarEntry));
        InputStream is = FIS_IN.get(zis);

        // Start it as a DEFLATE....
        jarOut.putNextEntry(outEntry);

        // But swap out the method to STORE to the bytes don't get compressed.
        // This works because ZipFile doesn't make a defensive copy.
        outEntry.setMethod(ZipEntry.STORED);
        outEntry.setSize(jarEntry.getCompressedSize());
        ByteStreams.copy(is, jarOut);
      } catch (IOException e) {
        throw closer.rethrow(e);
      } finally {
        closer.close();
      }

      // The internal CRC is now wrong, so hack it before we close the entry.
      CRC_VALUE.set(ZOS_CRC.get(jarOut), (int) jarEntry.getCrc());
      jarOut.closeEntry();

      // Restore entry back to normal, so it will be written out correctly at the end.
      outEntry.setMethod(ZipEntry.DEFLATED);
      outEntry.setSize(jarEntry.getSize());
    }
  }

  private static boolean usesDataDescriptor(ZipEntry jarEntry) {
    return (ZE_FLAG.get(jarEntry) & DATA_DESCRIPTOR_FLAG) != 0;
  }

  private static JarEntry normalizedEntry(JarEntry jarEntry, long time) {
    JarEntry entry = new JarEntry(jarEntry.getName());
    entry.setMethod(jarEntry.getMethod());
    entry.setSize(jarEntry.getSize());
    entry.setCompressedSize(jarEntry.getCompressedSize());
    entry.setCrc(jarEntry.getCrc());
    entry.setComment(jarEntry.getComment());
    entry.setExtra(withoutTimestamps(jarEntry.getExtra()));
    entry.setTime(time);
    return entry;
  }

  @Nullable
  private static byte[] withoutTimestamps(@Nullable byte[] extra) {
    if (extra == null) {
      return null;
    }
    ByteArrayOutputStream kept = new ByteArrayOutputStream(extra.length);
    int offset = 0;
    while (offset + 4 <= extra.length) {
      int tag = (extra[offset] & 0xff) | (extra[offset + 1] & 0xff) << 8;
      int size = (extra[offset + 2] & 0xff) | (extra[offset + 3] & 0xff) << 8;
      int end = Math.min(offset + 4 + size, extra.length);
      if (tag != EXTENDED_TIMESTAMP_TAG && tag != NTFS_TAG) {
        kept.write(extra, offset, end - offset);
      }
      offset = end;
    }
    return kept.size() == 0 ? null : kept.toByteArray();
  }

  private static void copyEntrySlow(
      JarOutputStream jarOut, String name, JarFile jarIn, JarEntry jarEntry, @Nullable Long time)
      throws IOException {
    JarEntry outEntry = new JarEntry(name);
    if (time == null) {
      outEntry.setTime(jarEntry.getTime());
      outEntry.setExtra(jarEntry.getExtra());
    } else {
      outEntry.setExtra(withoutTimestamps(jarEntry.getExtra()));
      outEntry.setTime(time);
    }
    outEntry.setComment(jarEntry.getComment());
    Closer closer = Closer.create();
    try {
      InputStream is = closer.register(jarIn.getInputStream(jarEntry));
      jarOut.putNextEntry(outEntry);
      ByteStreams.copy(is, jarOut);
    } catch (IOException e) {
      throw closer.rethrow(e);
    } finally {
      closer.close();
    }
    jarOut.closeEntry();
  }

  private JarEntryCopier() {
    // utility
  }
}
