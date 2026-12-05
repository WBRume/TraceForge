using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

internal static class CheckoutMetadata
{
    private const int FileAttributeTagInfo = 9;
    private const int FileFullDirectoryInfo = 14;
    private const int DirectoryAttribute = 0x10;
    private const int ReparsePoint = 0x400;
    private const int NoMoreFiles = 18;
    private const int BufferSize = 64 * 1024;
    // FILE_FULL_DIR_INFO places its variable-length UTF-16 name after EaSize.
    private const int NameOffset = 68;

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafeFileHandle CreateFile(
        string path, uint access, uint share, IntPtr security, uint disposition, uint flags, IntPtr template);

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetFileInformationByHandleEx(SafeFileHandle handle, int kind, IntPtr buffer, int length);

    private static void ReadDirectory(string path, HashSet<string> wanted, IntPtr buffer)
    {
        const uint ListDirectory = 1;
        const uint ReadWriteDeleteSharing = 7;
        const uint OpenExisting = 3;
        const uint OpenDirectoryWithoutFollowingLinks = 0x02200000;
        using (SafeFileHandle handle = CreateFile(path, ListDirectory, ReadWriteDeleteSharing, IntPtr.Zero,
            OpenExisting, OpenDirectoryWithoutFollowingLinks, IntPtr.Zero))
        {
            if (handle.IsInvalid || !GetFileInformationByHandleEx(handle, FileAttributeTagInfo, buffer, 8))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            int attributes = Marshal.ReadInt32(buffer);
            if ((attributes & (DirectoryAttribute | ReparsePoint)) != DirectoryAttribute)
                throw new InvalidOperationException("COLLABORATION_SYMLINK_UNSUPPORTED");

            while (wanted.Count > 0)
            {
                if (!GetFileInformationByHandleEx(handle, FileFullDirectoryInfo, buffer, BufferSize))
                {
                    int error = Marshal.GetLastWin32Error();
                    if (error == NoMoreFiles) break;
                    throw new Win32Exception(error);
                }
                int offset = 0;
                int next;
                do
                {
                    next = Marshal.ReadInt32(buffer, offset);
                    int length = Marshal.ReadInt32(buffer, offset + 60);
                    if (length < 0 || length % 2 != 0 || length > BufferSize - offset - NameOffset)
                        throw new InvalidOperationException("INVALID_CHECKOUT_METADATA");
                    string name = Marshal.PtrToStringUni(IntPtr.Add(buffer, offset + NameOffset), length / 2);
                    if (wanted.Remove(name))
                    {
                        int flags = Marshal.ReadInt32(buffer, offset + 56);
                        long created = Marshal.ReadInt64(buffer, offset + 8);
                        long written = Marshal.ReadInt64(buffer, offset + 24);
                        long changed = Marshal.ReadInt64(buffer, offset + 32);
                        if ((flags & (DirectoryAttribute | ReparsePoint)) != 0)
                            throw new InvalidOperationException("COLLABORATION_SYMLINK_UNSUPPORTED");
                        // FILETIME ticks are 100 ns.
                        if (changed > Math.Max(created, written) + 10000)
                            throw new InvalidOperationException("COLLABORATION_COMMIT_CHECKOUT_REQUIRED");
                        Console.WriteLine(name + "\t" + Marshal.ReadInt64(buffer, offset + 40).ToString(CultureInfo.InvariantCulture));
                    }
                    if (next != 0 && (next < NameOffset || next > BufferSize - offset - NameOffset))
                        throw new InvalidOperationException("INVALID_CHECKOUT_METADATA");
                    offset += next;
                } while (next != 0);
            }
            if (wanted.Count != 0) throw new InvalidOperationException("SNAPSHOT_FILE_CHANGED_DURING_CAPTURE");
        }
    }

    static int Main(string[] args)
    {
        Console.InputEncoding = new UTF8Encoding(false, true);
        var output = new System.IO.StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false, true), BufferSize);
        Console.SetOut(output);
        IntPtr buffer = Marshal.AllocHGlobal(BufferSize);
        try
        {
            string directory;
            while ((directory = Console.ReadLine()) != null)
            {
                string files = Console.ReadLine();
                var wanted = new HashSet<string>(files.Split('\t'), StringComparer.Ordinal);
                Console.WriteLine(directory);
                ReadDirectory(directory == "." ? args[0] : args[0] + "\\" + directory.Replace('/', '\\'), wanted, buffer);
                Console.WriteLine();
            }
            output.Flush();
            return 0;
        }
        catch (Exception error)
        {
            Console.Error.WriteLine(error.Message);
            return 1;
        }
        finally
        {
            Marshal.FreeHGlobal(buffer);
        }
    }
}
