import os, re, sys, tarfile, io, gzip, hashlib

PD = sys.argv[1] if len(sys.argv) > 1 else '/data/ib/packages'


def control(fn):
    with tarfile.open(os.path.join(PD, fn)) as t:
        for m in t.getmembers():
            if m.name.lstrip('./').startswith('control.tar'):
                inner = tarfile.open(fileobj=io.BytesIO(t.extractfile(m).read()))
                for f in inner.getmembers():
                    if f.name.lstrip('./') == 'control':
                        return inner.extractfile(f).read().decode('utf-8', 'replace')
    return ''


def index():
    out, n, skip = [], 0, 0
    for fn in sorted(os.listdir(PD)):
        if not fn.endswith('.ipk'):
            continue
        try:
            ctl = control(fn)
        except Exception:
            ctl = ''
        if not ctl:
            skip += 1
            continue
        fields, desc = {}, []
        for line in ctl.splitlines():
            if line.startswith(' ') and desc:
                desc.append(line.strip())
            elif ':' in line:
                k, v = line.split(':', 1)
                fields[k.strip()] = v.strip()
        path = os.path.join(PD, fn)
        block = ['Package: %s' % fields.get('Package', ''),
                 'Version: %s' % fields.get('Version', '')]
        for k in ('Depends', 'Provides', 'Conflicts', 'Replaces', 'Source', 'SourceName',
                  'License', 'Section', 'SourceDateEpoch', 'Maintainer', 'URL'):
            if k in fields:
                block.append('%s: %s' % (k, fields[k]))
        block.append('Architecture: %s' % fields.get('Architecture', ''))
        if 'Installed-Size' in fields:
            block.append('Installed-Size: %s' % fields['Installed-Size'])
        block += ['Filename: %s' % fn,
                  'Size: %d' % os.path.getsize(path),
                  'SHA256sum: %s' % hashlib.sha256(open(path, 'rb').read()).hexdigest()]
        if desc:
            block.append('Description: ' + desc[0])
            for d in desc[1:]:
                block.append(' ' + d)
        out.append('\n'.join(block))
        n += 1
    text = '\n\n'.join(out) + '\n'
    open(os.path.join(PD, 'Packages'), 'w', encoding='utf-8').write(text)
    with gzip.open(os.path.join(PD, 'Packages.gz'), 'wb', compresslevel=9) as g:
        g.write(text.encode('utf-8'))
    print('[feedindex] %d 个包已索引，跳过 %d' % (n, skip))


index()
