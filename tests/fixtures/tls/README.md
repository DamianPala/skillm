These certificates are for local tests only. The server key is public test data and the CA key is discarded after signing.

Run these commands in the fixture directory with OpenSSL:

```sh
openssl req -x509 -newkey rsa:2048 -noenc -sha256 -days 36525 -subj /CN=skillm-test-ca -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign -keyout ca-key.pem -out ca.pem
openssl req -new -newkey rsa:2048 -noenc -sha256 -subj /CN=skills.example.com -addext subjectAltName=DNS:skills.example.com -addext extendedKeyUsage=serverAuth -keyout server-key.pem -out server.csr
openssl x509 -req -in server.csr -CA ca.pem -CAkey ca-key.pem -copy_extensions copy -days 36525 -sha256 -out server.pem
```

Keep only `ca.pem`, `server.pem` and `server-key.pem` as fixtures.
