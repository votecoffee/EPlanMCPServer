using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text;
using System.Threading.Tasks;

namespace EplanRelay {
    internal sealed class IdleXmlRelay {
        private const int IdleMilliseconds=30000;
        private readonly string python, cwd;
        private readonly string[] argv;
        private readonly Binding binding;
        private readonly Frames input;
        private readonly Frame initialization, initialized;
        private readonly Profile profile;
        private readonly Stream output, error;
        private readonly FrontendLease lease;
        private Task<Frame> incoming, outgoing;
        private Task stderr;
        private Process child;
        private Frames replies;
        private Stream target;
        private string nonce, resume;
        private bool protectedSession;

        internal IdleXmlRelay(string python,string[] argv,string cwd,Binding binding,Frames input,
                              Frame initialization,Frame initialized,Profile profile,Stream output,Stream error,
                              FrontendLease lease) {
            this.python=python; this.argv=argv; this.cwd=cwd; this.binding=binding; this.input=input;
            this.initialization=initialization; this.initialized=initialized; this.profile=profile;
            this.output=output; this.error=error; this.lease=lease;
        }

        internal static bool XmlOnly(Frame frame) {
            Json message=DiscoveryRelay.Parsed(frame);
            Json method=message==null ? null : message.Get("method");
            Json id=message==null ? null : message.Get("id");
            Json parameters=message==null ? null : message.Get("params");
            Json name=parameters==null ? null : parameters.Get("name");
            return method!=null && method.Text=="tools/call" && id!=null && name!=null && name.Text=="eplan_read_xml";
        }

        private static async Task Write(Stream stream,byte[] bytes) {
            await stream.WriteAsync(bytes,0,bytes.Length).ConfigureAwait(false);
            await stream.FlushAsync().ConfigureAwait(false);
        }

        private async Task Activate(Frame first) {
            binding.Verify();
            nonce=Guid.NewGuid().ToString("N");
            var start=new ProcessStartInfo { FileName=python,Arguments=String.Join(" ",argv.Select(Relay.Quote)),
                WorkingDirectory=cwd,UseShellExecute=false,CreateNoWindow=true,
                RedirectStandardInput=true,RedirectStandardOutput=true,RedirectStandardError=true };
            start.EnvironmentVariables["EPLAN_STAGE_IDLE_NONCE"]=nonce;
            start.EnvironmentVariables.Remove("EPLAN_STAGE_IDLE_RESUME");
            if(resume!=null) start.EnvironmentVariables["EPLAN_STAGE_IDLE_RESUME"]=resume;
            child=new Process { StartInfo=start };
            if(!child.Start() || child.Handle==IntPtr.Zero) throw new IOException("Original XML backend handle unavailable");
            target=child.StandardInput.BaseStream;
            replies=new Frames(child.StandardOutput.BaseStream);
            stderr=Relay.Copy(child.StandardError.BaseStream,error);
            await Write(target,initialization.Bytes).ConfigureAwait(false);
            outgoing=replies.Read();
            Task deadline=Task.Delay(30000);
            var queue=new List<Frame> { first };
            int bytes=first.Bytes.Length;
            while(!outgoing.IsCompleted || (incoming!=null && incoming.IsCompleted)) {
                Task winner=await Task.WhenAny(outgoing,incoming,lease.Lost.Task,deadline).ConfigureAwait(false);
                if(winner==lease.Lost.Task || winner==deadline || deadline.IsCompleted || lease.Lost.Task.IsCompleted)
                    throw new IOException("XML backend initialization was not verified before dispatch");
                if(winner==outgoing && !incoming.IsCompleted) break;
                Frame next=await incoming.ConfigureAwait(false);
                if(next==null) throw new IOException("Client closed before XML dispatch");
                queue.Add(next);
                bytes+=next.Bytes.Length;
                if(queue.Count>16 || bytes>1048576) throw new IOException("XML backend activation queue bound exceeded");
                incoming=input.Read();
            }
            Frame frame=await outgoing.ConfigureAwait(false);
            Json reply=frame==null ? null : DiscoveryRelay.Parsed(frame);
            Json expected=DiscoveryRelay.Parsed(initialization).Get("id");
            if(reply==null || reply.Get("id")==null || reply.Get("id").Id!=expected.Id ||
               reply.Get("result")==null || reply.Get("result").Canonical()!=Json.Parse(profile.Initialize).Canonical())
                throw new IOException("XML backend initialization changed; no dispatch");
            await Write(target,initialized.Bytes).ConfigureAwait(false);
            var cancelled=new HashSet<string>(StringComparer.Ordinal);
            foreach(Frame queued in queue) {
                Json message=DiscoveryRelay.Parsed(queued);
                Json method=message==null ? null : message.Get("method");
                Json parameters=message==null ? null : message.Get("params");
                Json id=parameters==null ? null : parameters.Get("requestId");
                if(method!=null && method.Text=="notifications/cancelled" && id!=null) cancelled.Add(id.Id);
            }
            foreach(Frame queued in queue) {
                Json message=DiscoveryRelay.Parsed(queued);
                Json id=message==null ? null : message.Get("id");
                if(id!=null && cancelled.Contains(id.Id))
                    await DiscoveryRelay.Send(output,id,null,"Request cancelled before backend dispatch.").ConfigureAwait(false);
                else await Forward(queued).ConfigureAwait(false);
            }
            outgoing=replies.Read();
        }

        private async Task Forward(Frame frame) {
            if(!XmlOnly(frame)) protectedSession=true;
            await Write(target,frame.Bytes).ConfigureAwait(false);
        }

        private async Task<bool> Checkpoint() {
            // The main loop forwards no new client frame until this fence answers.
            string command="{\"jsonrpc\":\"2.0\",\"id\":\""+nonce+"\",\"method\":\"_eplan/idle\",\"params\":{\"nonce\":\""+nonce+"\"}}\n";
            await Write(target,Encoding.UTF8.GetBytes(command)).ConfigureAwait(false);
            Task deadline=Task.Delay(5000);
            while(true) {
                Task winner=await Task.WhenAny(outgoing,deadline,lease.Lost.Task).ConfigureAwait(false);
                if(winner!=outgoing) throw new IOException("XML checkpoint answer uncertain; no restart");
                Frame frame=await outgoing.ConfigureAwait(false);
                if(frame==null) throw new IOException("Original XML backend departed during checkpoint");
                Json reply=DiscoveryRelay.Parsed(frame), id=reply==null ? null : reply.Get("id");
                if(id==null || id.Text!=nonce) {
                    await Write(output,frame.Bytes).ConfigureAwait(false);
                    outgoing=replies.Read();
                    continue;
                }
                Json result=reply.Get("result"), state=result==null ? null : result.Get("state");
                if(state==null) throw new IOException("Private XML checkpoint reply invalid");
                outgoing=replies.Read();
                if(state.Text=="busy" || state.Text=="protected") {
                    protectedSession=state.Text=="protected";
                    Console.Error.WriteLine("EPLAN XML idle "+state.Text);
                    return false;
                }
                Json saved=result.Get("resume");
                if(state.Text!="quiescent" || saved==null || saved.Text==null || saved.Text.Length>22000)
                    throw new IOException("Private XML checkpoint observation state invalid");
                await Drain(true).ConfigureAwait(false);
                resume=saved.Text;
                Console.Error.WriteLine("EPLAN XML idle retired");
                return true;
            }
        }

        private async Task Drain(bool fenced) {
            if(child==null) return;
            if(target!=null) { target.Dispose(); target=null; }
            if(outgoing==null) outgoing=replies.Read();
            Task deadline=Task.Delay(15000);
            bool extra=false;
            while(await Task.WhenAny(outgoing,deadline).ConfigureAwait(false)==outgoing) {
                Frame frame=await outgoing.ConfigureAwait(false);
                if(frame==null) break;
                extra=true;
                await Write(output,frame.Bytes).ConfigureAwait(false);
                outgoing=replies.Read();
            }
            if(!outgoing.IsCompleted || !child.WaitForExit(0)) {
                Task exited=Task.Run(()=>child.WaitForExit());
                if(await Task.WhenAny(exited,deadline).ConfigureAwait(false)!=exited)
                    throw new IOException("Original XML backend drain remains uncertain");
            }
            if(!outgoing.IsCompleted || await outgoing.ConfigureAwait(false)!=null ||
               await Task.WhenAny(stderr,deadline).ConfigureAwait(false)!=stderr)
                throw new IOException("Original XML backend pipes did not drain");
            await stderr.ConfigureAwait(false);
            int code=child.ExitCode;
            child.Dispose(); child=null; outgoing=null;
            if(code!=0 || (fenced && extra)) throw new IOException("Original XML backend did not close cleanly");
        }

        internal async Task<int> Run(Frame first) {
            incoming=input.Read();
            try {
                while(true) {
                    if(first!=null && child==null) {
                        await Activate(first).ConfigureAwait(false);
                        first=null;
                    }
                    Task idle=child==null || protectedSession ? Task.Delay(-1) : Task.Delay(IdleMilliseconds);
                    Task winner=child==null ?
                        await Task.WhenAny(incoming,lease.Lost.Task).ConfigureAwait(false) :
                        await Task.WhenAny(incoming,outgoing,lease.Lost.Task,idle).ConfigureAwait(false);
                    if(lease.Lost.Task.IsCompleted) return 0;
                    if(winner==incoming) {
                        Frame frame=await incoming.ConfigureAwait(false);
                        if(frame==null) return 0;
                        incoming=input.Read();
                        if(child==null) first=frame;
                        else await Forward(frame).ConfigureAwait(false);
                    } else if(winner==outgoing) {
                        Frame frame=await outgoing.ConfigureAwait(false);
                        if(frame==null) throw new IOException("Original XML backend departed outside checkpoint");
                        await Write(output,frame.Bytes).ConfigureAwait(false);
                        outgoing=replies.Read();
                    } else if(winner==idle) {
                        await Checkpoint().ConfigureAwait(false);
                    }
                }
            } finally {
                Drain(false).GetAwaiter().GetResult();
            }
        }
    }
}
