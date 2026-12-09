def infra():
    x = input().split(' ')
    nloc = int(x[0])
    x = input().split(' ')
    larg_min = int(x[0])
    larg_max = int(x[1])
    comp_min = int(x[2])
    comp_max = int(x[3])
    alt_min = int(x[4])
    x = input().split(' ')
    orig = int(x[0])
    end = int(x[1])
    count = 0
    x = input().split(' ')
    while x[0] != '-1':
        larg = int(x[2])
        comp = int(x[3])
        alt = int(x[4])
        if larg >= larg_min and comp >= comp_min and (alt >= alt_min):
            count = count + 1
        x = input().split(' ')
    print(count)
infra()
