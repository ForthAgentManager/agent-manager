\ block_file.f -- optional persistent backing store for the Block word set

' block         constant (ram-block-xt)
' buffer        constant (ram-buffer-xt)
' update        constant (ram-update-xt)
' save-buffers constant (ram-save-buffers-xt)
' empty-buffers constant (ram-empty-buffers-xt)
' flush         constant (ram-flush-xt)

variable block-file-id
variable current-block-buffer
-1 current-block-buffer !
create block-loaded 256 allot
create block-dirty  256 allot
block-loaded 256 erase
block-dirty 256 erase

: (block-flag)  ( block# table -- address )  + ;
: block-file-open?  ( -- flag )  block-file-id @ 0= 0= ;

: (clear-block-cache)
    block-loaded 256 erase
    block-dirty 256 erase
    -1 current-block-buffer !
    (ram-empty-buffers-xt) execute ;

: (load-file-block)
    { block-number address count ior -- address }
    block-number 1024 * 0 block-file-id @ reposition-file throw
    address 1024 block-file-id @ read-file to ior to count
    ior throw
    count 1024 < if address count + 1024 count - blank then
    1 block-number block-loaded (block-flag) c!
    address ;

: (file-block)
    { block-number address -- address }
    block-number current-block-buffer !
    block-number (ram-block-xt) execute to address
    block-file-open? if
        block-number block-loaded (block-flag) c@ 0= if
            block-number address 0 0 (load-file-block) to address
        then
    then
    address ;

: block  ( block# -- address )  0 (file-block) ;

: (file-buffer)
    { block-number address -- address }
    block-number current-block-buffer !
    block-number (ram-buffer-xt) execute to address
    1 block-number block-loaded (block-flag) c!
    address ;

: buffer  ( block# -- address )  0 (file-buffer) ;

: update
    block-file-open? 0= if (ram-update-xt) execute exit then
    current-block-buffer @ dup 0< if drop exit then
    1 swap block-dirty (block-flag) c! ;

: (save-file-block)
    { block-number address -- }
    block-number 1024 * 0 block-file-id @ reposition-file throw
    block-number (ram-block-xt) execute to address
    address 1024 block-file-id @ write-file throw
    0 block-number block-dirty (block-flag) c! ;

: save-buffers
    block-file-open? 0= if (ram-save-buffers-xt) execute exit then
    256 0 ?do
        i block-dirty (block-flag) c@ if i 0 (save-file-block) then
    loop
    block-file-id @ flush-file throw ;

: empty-buffers  ( -- )  (clear-block-cache) ;
: flush  ( -- )
    block-file-open? 0= if (ram-flush-xt) execute exit then
    save-buffers empty-buffers ;

: close-block-file  ( -- ior )
    block-file-open? 0= if 0 exit then
    save-buffers
    block-file-id @ close-file >r
    0 block-file-id !
    empty-buffers
    r> ;

: (use-block-file)
    { ca u fileid ior -- ior }
    block-file-open? if
        close-block-file dup if exit then drop
    then
    ca u r/w open-file to ior to fileid
    ior if ca u r/w create-file to ior to fileid then
    ior if ior exit then
    fileid block-file-id !
    empty-buffers
    0 ;

: use-block-file  ( ca u -- ior )  0 0 (use-block-file) ;
