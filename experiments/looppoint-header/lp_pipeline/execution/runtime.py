"""QEMU plugin build and capture options; no graph or map decisions."""
import subprocess
import shutil
from lp_pipeline.paths import ROOT as HERE
from lp_pipeline.files import dump, sha

def build_plugins(root):
    tools=root/'tools';tools.mkdir(parents=True,exist_ok=True)
    include=HERE.parents[1]/'include/plugins'
    flags=subprocess.check_output(['pkg-config','--cflags','--libs','glib-2.0'],text=True).split()
    for source,name in [('dcfg_collect.c','libdcfg.so'),('looppoint.c','libprofile-apply.so'),('validate_region.c','libvalidate.so')]:
        command=['gcc','-std=c11','-D_POSIX_C_SOURCE=200809L','-O2','-Wall','-Wextra','-Werror','-fPIC','-shared',f'-I{include}',
                 str(HERE/'frontend'/source),'-o',str(tools/name),*flags,'-lz']
        subprocess.run(command,check=True)
        dump(tools/(name+'.build.json'),{'command':command,'source_sha256':sha(HERE/'frontend'/source),'output_sha256':sha(tools/name)})
    shutil.copyfile(tools/'libprofile-apply.so',tools/'libprofile-canonical.so')

def collector_options(a,mapping,out,polls=None):
    result=f'{a.root}/tools/libdcfg.so,mode=instruction,functions={a.root}/functions.tsv,out={out},binary-hash={mapping["binary_sha256"]},roi-begin={mapping["roi_begin"]},roi-end={mapping["roi_end"]}'
    if polls:result+=f',polls={polls}'
    return result
