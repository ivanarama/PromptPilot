    location = /control { return 302 /control/; }
    location = /control/ {
        limit_except GET { deny all; }
        limit_req zone=pp_team burst=10 nodelay;
        proxy_pass_request_headers off;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        add_header Referrer-Policy no-referrer always;
        add_header X-Content-Type-Options nosniff always;
        proxy_pass http://10.0.0.2:8744/;
    }
    location ~ ^/control/v1/(status|decisions|team-status|team-direction|team-toggle-limit|profile|assign|node-pause|schedule|enqueue|withdraw)$ {
        limit_except POST { deny all; }
        limit_req zone=pp_team burst=10 nodelay;
        limit_req_status 429;
        client_max_body_size 16k;
        proxy_pass_request_headers off;
        proxy_set_header Authorization $http_authorization;
        proxy_set_header Content-Type application/json;
        proxy_set_header Content-Length $content_length;
        proxy_next_upstream off;
        proxy_connect_timeout 3s;
        proxy_read_timeout 15s;
        access_log off;
        rewrite ^/control(/v1/.*)$ $1 break;
        proxy_pass http://10.0.0.2:8744;
    }
