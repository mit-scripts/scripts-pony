import base64
from datetime import datetime
try:
    from html.parser import HTMLParser
except ImportError:
    from HTMLParser import HTMLParser
import re
from OpenSSL import crypto
import pyasn1.codec.der.decoder as der_decoder
from pyasn1_modules.rfc2459 import SubjectAltName
import requests
import urllib
import zipfile
import io

# msg_to_pem needs to make web requests to deal with certificate emails from
# CERTInext, but us.certinext.io uses a "Kubernetes Ingress Controller Fake
# Certificate" when no TLS SNI value is set, which we can't verify.  Since old
# versions of Python 2 do not have SNI support, we use a workaround that uses
# PyOpenSSL.
import urllib3.contrib.pyopenssl
urllib3.contrib.pyopenssl.inject_into_urllib3()

        
SCRIPTS_PUBKEY = base64.b64decode(
    """\
MIIBjQIBAAKCAYEAm2ebxPPAPbCbotg3pQJXdwyBPKFAAkJv46x+Ty29wa6Rb5LMouZwfZ2i7GFI
r6eTWvFzvHPVverROe2mTfCm9rC14wuOm81WOu7SNZgqJDKZNoNT2DhvRORpoQF/jVT8taPbh1cQ
oM6Mzok1QUboJGenEpF8NDy7kiaDqNcJyfSOqOOPTijscdTWqTiNX0jucbfhZNw7TnlzGMG9Ezgo
lpi80hDD94TuAsMDueERdwGvylUOps+Lgho5yze9Y4mjs2GFsm7UY9gnZtl9L7PDdUXZDeanRoaW
fNGh2AijQOqHwf5/uHAIwqNebhgA4+oF721WHNgcgw+82WePnaTFjoihUgoqoYiMmRWRqPbIYhi5
ntCwhktRAytiFrjP2LoZxKPPjhvI7nXbytzuUAh6w/R79WaHasfn8cSxEfBQur3tOk1IOnJT4EWO
KGjVRZPdBqkw3A07GSfCnAKOOkGcX3FBCkETPHgcL4xa0wpatW/dNs1s11xIUg+fXSDJ6+LZAgMB
AAE=
"""
)


def pem_to_certs(data):
    return [
        crypto.load_certificate(crypto.FILETYPE_PEM, m.group(0))
        for m in re.finditer(
            b"-----BEGIN CERTIFICATE-----\r?\n.+?\r?\n-----END CERTIFICATE-----",
            data,
            re.DOTALL,
        )
    ]

def pem_to_chain(data):
    certs = pem_to_certs(data)
    # Find the leaf certificate
    leaf, = [
        c for c in certs if not any(c1.get_issuer() == c.get_subject() for c1 in certs)
    ]

    assert not any(
        leaf.get_extension(e).get_short_name() == b"basicConstraints"
        and str(leaf.get_extension(e)) != "CA:FALSE"
        for e in range(leaf.get_extension_count())
    ), "certificate is a CA"

    # Put the chain in the right order, and delete any self-signed root
    chain = [leaf]
    count = 1
    while True:
        issuers = [c for c in certs if chain[-1].get_issuer() == c.get_subject()]
        if not issuers:
            break
        issuer, = issuers
        assert issuer not in chain
        count += 1
        if issuer.get_issuer() == issuer.get_subject():
            break
        chain.append(issuer)
    assert count == len(certs)

    return chain


def chain_to_scripts(chain):
    return b" ".join(
        base64.b64encode(crypto.dump_certificate(crypto.FILETYPE_ASN1, c))
        for c in chain
    )


def scripts_to_chain(data):
    return [
        crypto.load_certificate(crypto.FILETYPE_ASN1, base64.b64decode(d))
        for d in data.split(b" ")
    ]


def chain_to_pem(chain):
    return b"".join(crypto.dump_certificate(crypto.FILETYPE_PEM, c) for c in chain)


def chain_subject_names(chain):
    names = {
        name for field, name in chain[0].get_subject().get_components() if field == "CN"
    }
    for i in range(chain[0].get_extension_count()):
        ext = chain[0].get_extension(i)
        if ext.get_short_name() == "subjectAltName":
            value, substrate = der_decoder.decode(
                ext.get_data(), asn1Spec=SubjectAltName()
            )
            assert substrate == b""
            for component in value:
                if component.getName() == "dNSName":
                    names.add(str(component.getComponent()))
    return names


def chain_notAfter(chain):
    return min(datetime.strptime(c.get_notAfter(), "%Y%m%d%H%M%SZ") for c in chain)


def chain_should_install(new_chain, old_chain=None):
    if (
        crypto.dump_privatekey(crypto.FILETYPE_ASN1, new_chain[0].get_pubkey())
        != SCRIPTS_PUBKEY
    ):
        return False

    if old_chain and not chain_notAfter(new_chain) > chain_notAfter(old_chain):
        return False

    if old_chain and not chain_subject_names(new_chain).issuperset(
        chain_subject_names(old_chain)
    ):
        return False

    # TODO actually verify the chain, once we have PyOpenSSL 0.15

    return True


URL_RE = re.compile(
    r"https://us\.certinext\.io/emSign-Subscriber/downloadCertificate\?x=(?:%2F|%2B|%3D|[a-zA-Z0-9])+" # URL-encoded base64 identifier
)


class MyHTMLParser(HTMLParser):
    def __init__(self, urls):
        HTMLParser.__init__(self)
        self.urls = urls

    def handle_starttag(self, tag, attrs):
        self.urls.update(url for attr, value in attrs for url in URL_RE.findall(value))

    def handle_data(self, data):
        self.urls.update(URL_RE.findall(data))

def extract_certinext_zip(fh):
    with zipfile.ZipFile(fh) as certzip:
        fullchains = [ name for name in certzip.namelist() if name.endswith(u'_fullchain.pem') ]
        if fullchains:
            with certzip.open(fullchains[0]) as pem:
                return pem.read()
        else:
            raise RuntimeError('No fullchain file found in zip from certinext.')

def msg_to_pem(msg):
    urls = set()
    for part in msg.walk():
        payload = part.get_payload(decode=True)
        if payload is not None:
            try:
                maybe_zip = io.BytesIO(payload)
                if zipfile.is_zipfile(maybe_zip):
                    return extract_certinext_zip(maybe_zip)
            except:
                pass
            try:
                payload_str = payload.decode(part.get_content_charset("us-ascii"))
            except:
                # Skip if this part of the email isn't text, e.g. an image.
                continue
            if part.get_content_type() == "text/html":
                parser = MyHTMLParser(urls)
                parser.feed(payload_str)
                parser.close()
            else:
                urls.update(URL_RE.findall(payload_str))
    if not urls:
        return None
    url, = urls
    _, certinext_x = url.split('=', 1)
    certinext_x = urllib.unquote(certinext_x)
    for retry in range(20):
        # Two requests seem to be necessary for CERTInext. I assume the first
        # gives you cookies, and the second gives you what you actually want...
        s = requests.Session()
        r = s.get(url, verify=True)
        if r.status_code == 200:
            r = s.post('https://us.certinext.io/downloadSubscriberCertificate', data={'x': certinext_x}, verify=True)
            if r.status_code == 200:
                # ...as a zip file, of course.
                return extract_certinext_zip(io.BytesIO(r.content))
    r.raise_for_status()
    raise RuntimeError("Got HTTP status %d" % r.status_code)
