// Read-only, explicit-PID Win32 counters. No process enumeration or memory reads.
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Text;
using System.Threading;

namespace PerfCollect {
    public sealed class HostSnapshot {
        public ulong CreationTime;
        public double CpuSeconds;
        public ulong WorkingSetBytes, PrivateBytes, PeakWorkingSetBytes;
        public ulong IoReadTransferBytes, IoWriteTransferBytes;
    }
    public static class HostProcessCounters {
        static string N(double v) { return v.ToString("R", CultureInfo.InvariantCulture); }
        static string Q(string v) { return "\""+v.Replace("\\","\\\\").Replace("\"","\\\"").Replace("\r","\\r").Replace("\n","\\n")+"\""; }
        [StructLayout(LayoutKind.Sequential)] struct Memory {
            public uint Size, PageFaults;
            public UIntPtr PeakWorkingSet, WorkingSet, PeakPagedPool, PagedPool;
            public UIntPtr PeakNonPagedPool, NonPagedPool, Pagefile, PeakPagefile, PrivateUsage;
        }
        [StructLayout(LayoutKind.Sequential)] struct Io {
            public ulong ReadOperations, WriteOperations, OtherOperations;
            public ulong ReadBytes, WriteBytes, OtherBytes;
        }
        [DllImport("kernel32.dll", SetLastError=true)] static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
        [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
        [DllImport("kernel32.dll", SetLastError=true)] static extern bool GetProcessTimes(IntPtr handle, out ulong created, out ulong exited, out ulong kernel, out ulong user);
        [DllImport("kernel32.dll", SetLastError=true)] static extern bool GetExitCodeProcess(IntPtr handle, out uint code);
        [DllImport("kernel32.dll", SetLastError=true)] static extern bool GetProcessIoCounters(IntPtr handle, out Io value);
        [DllImport("psapi.dll", SetLastError=true)] static extern bool GetProcessMemoryInfo(IntPtr handle, ref Memory value, uint size);

        public static string Observe(int[] ids, int seconds, int intervalMs, string path, double compileSeconds) {
            int observer=Process.GetCurrentProcess().Id;
            Stopwatch setup=Stopwatch.StartNew();double setupCpu=Read(observer).CpuSeconds;
            using (StreamWriter writer=new StreamWriter(new FileStream(path,FileMode.CreateNew,FileAccess.Write,FileShare.Read),new UTF8Encoding(false))) {
                writer.AutoFlush=true;
                writer.WriteLine("{\"event\":\"meta\",\"observer_pid\":"+observer+",\"interval_ms\":"+intervalMs+",\"duration_s\":"+seconds+
                    ",\"observer_compile_s\":"+N(compileSeconds)+",\"clock\":\"host.stopwatch\",\"cpu_semantics\":\"percent_of_one_logical_processor; may exceed 100\",\"io_semantics\":\"all process transfers, not physical disk bytes\",\"device_access\":false}");
                foreach(int id in ids) {try {Read(id);} catch {}}
                // Let first-use CLR/PowerShell background JIT settle before observer_ready.
                // Its CPU and elapsed time remain explicitly reported as setup cost.
                N(.5);Q("warm");Thread.Sleep(5000);
                double setupElapsed=setup.Elapsed.TotalSeconds,setupCost=Read(observer).CpuSeconds-setupCpu;
                writer.WriteLine("{\"event\":\"observer_ready\",\"setup_s\":"+N(setupElapsed)+",\"setup_cpu_seconds\":"+N(setupCost)+"}");
                Dictionary<int,HostSnapshot> previous=new Dictionary<int,HostSnapshot>();
                Dictionary<int,double> times=new Dictionary<int,double>();HashSet<int> ended=new HashSet<int>();
                double startCpu=Read(observer).CpuSeconds;Stopwatch clock=Stopwatch.StartNew();double next=0;int count=0;
                while(clock.Elapsed.TotalSeconds<seconds) {
                    int wait=(int)Math.Ceiling((next-clock.Elapsed.TotalSeconds)*1000);if(wait>0)Thread.Sleep(wait);
                    if(clock.Elapsed.TotalSeconds>=seconds)break;
                    foreach(int id in ids) {
                        if(ended.Contains(id))continue;
                        try {
                            HostSnapshot row=Read(id),old;double t=clock.Elapsed.TotalSeconds;bool has=previous.TryGetValue(id,out old);
                            if(has&&old.CreationTime!=row.CreationTime) {writer.WriteLine("{\"event\":\"identity_changed\",\"process_id\":"+id+",\"elapsed_s\":"+N(t)+"}");ended.Add(id);continue;}
                            string cpu=has&&t>times[id]?N(100*(row.CpuSeconds-old.CpuSeconds)/(t-times[id])):"null";
                            writer.WriteLine("{\"event\":\"sample\",\"process_id\":"+id+",\"start_filetime\":"+row.CreationTime+
                                ",\"elapsed_s\":"+N(t)+",\"cpu_seconds\":"+N(row.CpuSeconds)+",\"cpu_percent_one_core\":"+cpu+
                                ",\"working_set_bytes\":"+row.WorkingSetBytes+",\"private_bytes\":"+row.PrivateBytes+",\"peak_working_set_bytes\":"+row.PeakWorkingSetBytes+
                                ",\"io_read_transfer_bytes\":"+row.IoReadTransferBytes+",\"io_write_transfer_bytes\":"+row.IoWriteTransferBytes+"}");
                            previous[id]=row;times[id]=t;count++;
                        } catch(Exception exc) {writer.WriteLine("{\"event\":\"unavailable\",\"process_id\":"+id+",\"elapsed_s\":"+N(clock.Elapsed.TotalSeconds)+",\"reason\":"+Q(exc.Message)+"}");ended.Add(id);}
                    }
                    next+=intervalMs/1000.0;if(next<clock.Elapsed.TotalSeconds)next=clock.Elapsed.TotalSeconds+intervalMs/1000.0;
                }
                double elapsed=clock.Elapsed.TotalSeconds,cost=Read(observer).CpuSeconds-startCpu;
                string result="{\"event\":\"summary\",\"samples\":"+count+",\"elapsed_s\":"+N(elapsed)+",\"observer_cpu_seconds\":"+N(cost)+
                    ",\"observer_mean_cpu_percent_one_core\":"+N(100*cost/elapsed)+",\"observer_setup_s\":"+N(setupElapsed)+
                    ",\"observer_setup_cpu_seconds\":"+N(setupCost)+",\"observer_compile_s\":"+N(compileSeconds)+",\"device_access\":false,\"output_file\":"+Q(path)+"}";
                writer.WriteLine(result);return result;
            }
        }

        public static HostSnapshot Read(int pid) {
            if (pid <= 0) throw new ArgumentOutOfRangeException("pid");
            IntPtr handle = OpenProcess(0x1000, false, pid); // QUERY_LIMITED_INFORMATION only
            if (handle == IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
            try {
                ulong created, exited, kernel, user; uint code; Io io;
                Memory memory = new Memory(); memory.Size = (uint)Marshal.SizeOf(typeof(Memory));
                if (!GetExitCodeProcess(handle, out code)) throw new Win32Exception(Marshal.GetLastWin32Error());
                if (code != 259) throw new InvalidOperationException("Process exited");
                if (!GetProcessTimes(handle, out created, out exited, out kernel, out user)
                    || !GetProcessMemoryInfo(handle, ref memory, memory.Size)
                    || !GetProcessIoCounters(handle, out io)) throw new Win32Exception(Marshal.GetLastWin32Error());
                return new HostSnapshot { CreationTime=created, CpuSeconds=(kernel+user)/10000000.0,
                    WorkingSetBytes=memory.WorkingSet.ToUInt64(), PrivateBytes=memory.PrivateUsage.ToUInt64(),
                    PeakWorkingSetBytes=memory.PeakWorkingSet.ToUInt64(),
                    IoReadTransferBytes=io.ReadBytes, IoWriteTransferBytes=io.WriteBytes };
            } finally { CloseHandle(handle); }
        }
    }
}
