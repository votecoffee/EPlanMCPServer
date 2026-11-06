using Microsoft.Win32;
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

namespace EplanRelay {
    internal sealed class SharedMetadataLease : IDisposable {
        private const int Slots = 19;
        private const ulong MiB = 1024 * 1024;
        private const ulong RequiredHeadroom = (Slots * 128 + (768 - 128) + 1024) * MiB;
        private readonly string state, receipt;
        private FileStream slot;
        private string body;

        [StructLayout(LayoutKind.Sequential)]
        private struct MemoryStatus {
            internal uint Length, Load;
            internal ulong Physical, AvailablePhysical, Commit, AvailableCommit, Virtual, AvailableVirtual, Extended;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct JobLimits {
            internal long ProcessTime, JobTime;
            internal uint Flags;
            internal UIntPtr MinWorkingSet, MaxWorkingSet;
            internal uint ActiveProcesses;
            internal UIntPtr Affinity;
            internal uint Priority, Scheduling;
            internal ulong ReadOps, WriteOps, OtherOps, ReadBytes, WriteBytes, OtherBytes;
            internal UIntPtr ProcessMemory, JobMemory, PeakProcessMemory, PeakJobMemory;
        }

        [DllImport("kernel32.dll", SetLastError=true)] private static extern bool GlobalMemoryStatusEx(ref MemoryStatus memory);
        [DllImport("kernel32.dll", SetLastError=true)] private static extern IntPtr CreateJobObject(IntPtr security, string name);
        [DllImport("kernel32.dll", SetLastError=true)] private static extern bool SetInformationJobObject(IntPtr job, int kind, ref JobLimits limits, int length);
        [DllImport("kernel32.dll", SetLastError=true)] private static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
        [DllImport("kernel32.dll", SetLastError=true)] private static extern bool CloseHandle(IntPtr handle);

        internal static void BoundCurrentProcess() {
            IntPtr job=CreateJobObject(IntPtr.Zero,null);
            if(job==IntPtr.Zero) throw new Win32Exception();
            var limits=new JobLimits {
                // One actor, process memory limit, silent child breakaway, kill on last handle.
                Flags=0x8 | 0x100 | 0x1000 | 0x2000, ActiveProcesses=1, ProcessMemory=(UIntPtr)(128*MiB)
            };
            using(var current=Process.GetCurrentProcess()) {
                if(!SetInformationJobObject(job,9,ref limits,Marshal.SizeOf(typeof(JobLimits))) ||
                   !AssignProcessToJobObject(job,current.Handle)) {
                    int error=Marshal.GetLastWin32Error();
                    CloseHandle(job);
                    throw new Win32Exception(error);
                }
            }
            // The kernel closes this non-inherited handle when its original owner exits.
        }

        private static void RejectLinks(string path) {
            for(string item=path;item!=null;item=Path.GetDirectoryName(item)) {
                if((File.GetAttributes(Relay.IOPath(item)) & FileAttributes.ReparsePoint)!=0)
                    throw new IOException("Linked EPLAN admission path refused");
            }
        }

        private FileStream TryLock(string resource) {
            string name=Relay.Digest(Encoding.UTF8.GetBytes(resource))+".lock";
            string path=Path.Combine(state,"locks",name);
            var stream=new FileStream(Relay.IOPath(path),FileMode.OpenOrCreate,FileAccess.ReadWrite,FileShare.ReadWrite);
            try {
                RejectLinks(path);
                // Legacy Python initializes empty lock files before trying the lock.
                if(stream.Length==0) {
                    stream.WriteByte(0);
                    stream.Flush();
                }
                stream.Lock(0,1);
                return stream;
            } catch(IOException error) {
                stream.Dispose();
                if((error.HResult & 0xffff)==33) return null;
                throw;
            } catch {
                stream.Dispose();
                throw;
            }
        }

        private FileStream Policy() {
            var clock=Stopwatch.StartNew();
            do {
                FileStream policy=TryLock("new-work-capacity-policy");
                if(policy!=null) return policy;
                Thread.Sleep(25);
            } while(clock.ElapsedMilliseconds<5000);
            throw new IOException("EPLAN metadata policy lock wait expired");
        }

        private static void Publish(string path,string json,bool replace) {
            string temp=path+"."+Guid.NewGuid().ToString("N")+".tmp";
            using(var output=new FileStream(Relay.IOPath(temp),FileMode.CreateNew,FileAccess.Write,FileShare.None)) {
                byte[] bytes=Encoding.UTF8.GetBytes(json);
                output.Write(bytes,0,bytes.Length);
                output.Flush(true);
            }
            if(replace) File.Replace(Relay.IOPath(temp),Relay.IOPath(path),null);
            else File.Move(Relay.IOPath(temp),Relay.IOPath(path));
        }

        internal SharedMetadataLease(string state) {
            this.state=Path.GetFullPath(state);
            Directory.CreateDirectory(this.state);
            RejectLinks(this.state);
            Directory.CreateDirectory(Path.Combine(this.state,"locks"));
            RejectLinks(Path.Combine(this.state,"locks"));
            string receipts=Path.Combine(this.state,"frontdoor-leases");
            Directory.CreateDirectory(receipts);
            RejectLinks(receipts);
            receipt=Path.Combine(receipts,Guid.NewGuid().ToString("N")+".json");
            using(var policy=Policy()) {
                try {
                    int index;
                    for(index=0;index<Slots;index++) {
                        slot=TryLock("metadata-frontdoor:"+index.ToString(CultureInfo.InvariantCulture));
                        if(slot!=null) break;
                    }
                    if(slot==null) throw new IOException("EPLAN metadata capacity full; existing peers preserved");
                    // New relays must leave another kernel slot available for Python activation.
                    // All normal contenders use the same policy lock around slot admission.
                    bool activationSlotAvailable=false;
                    for(int candidate=0;candidate<Slots;candidate++) {
                        if(candidate==index) continue;
                        using(var activation=TryLock("metadata-frontdoor:"+candidate.ToString(CultureInfo.InvariantCulture))) {
                            if(activation==null) continue;
                            activationSlotAvailable=true;
                            break;
                        }
                    }
                    if(!activationSlotAvailable)
                        throw new IOException("EPLAN metadata capacity reserved for Python activation");
                    int records=0;
                    foreach(string record in Directory.EnumerateFiles(Relay.IOPath(receipts),"*.json"))
                        if(++records>=4096) throw new IOException("EPLAN metadata history exceeds its review bound");
                    var memory=new MemoryStatus { Length=(uint)Marshal.SizeOf(typeof(MemoryStatus)) };
                    if(!GlobalMemoryStatusEx(ref memory)) throw new Win32Exception();
                    // Charge the complete original envelope without granting any residency credit.
                    if(memory.AvailablePhysical<RequiredHeadroom || memory.AvailableCommit<RequiredHeadroom)
                        throw new IOException("Insufficient EPLAN metadata headroom for bounded coexistence");
                    string machine;
                    using(var local=RegistryKey.OpenBaseKey(RegistryHive.LocalMachine,RegistryView.Registry64))
                    using(var key=local.OpenSubKey(@"SOFTWARE\Microsoft\Cryptography"))
                        machine=Guid.Parse((string)key.GetValue("MachineGuid")).ToString("D");
                    using(var current=Process.GetCurrentProcess()) {
                        body="{\"schema_version\":1,\"capacity_contract\":2,\"slot\":"+index.ToString(CultureInfo.InvariantCulture)+
                            ",\"owner\":{\"host_id\":"+Json.Quote(Relay.Digest(Encoding.UTF8.GetBytes(machine)))+
                            ",\"pid\":"+current.Id.ToString(CultureInfo.InvariantCulture)+
                            ",\"created\":"+Json.Quote(current.StartTime.ToUniversalTime().ToFileTimeUtc().ToString(CultureInfo.InvariantCulture))+
                            ",\"executable\":"+Json.Quote(Path.GetFullPath(current.MainModule.FileName).ToLowerInvariant())+"}";
                    }
                    Publish(receipt,body+",\"state\":\"held\"}\n",false);
                } catch {
                    if(slot!=null) { slot.Dispose(); slot=null; }
                    throw;
                }
            }
        }

        public void Dispose() {
            if(slot==null) return;
            try {
                using(var policy=Policy()) {
                    Publish(receipt,body+",\"state\":\"closed\"}\n",true);
                    slot.Dispose();
                    slot=null;
                }
            } finally {
                if(slot!=null) { slot.Dispose(); slot=null; }
            }
        }
    }
}
